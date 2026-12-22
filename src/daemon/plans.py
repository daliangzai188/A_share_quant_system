"""计划与门禁（只读）：组合状态机决策、正式开仓动作、平仓计划判断、信号日数据检查、
涨停价估算、方案甲停手门禁。

由 scripts/trading_daemon.py 按职责纯搬移拆出（2026-11-14，项目优化第4步）；分层规则见 src/daemon/__init__.py。
"""
from __future__ import annotations

import datetime
import glob
import math
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from src.utils.config import load_json_config
from src.utils.time_utils import now_beijing, today_beijing
from src.market_rules import price_limit_pct
from src.portfolio_ace_m import (
    ACE_FULL_HARD_CAP_PCT,
    ACE_FULL_TARGET_PCT,
    A_TURNOVER_LIMIT_PCT,
    C_RISK_LIMIT_PCT,
    CL_LEGS,
    AC_LEGS,
    FRAMEWORK_ACE_M_L,
    al_joint_plan,
    cl_joint_plan,
    GATE_FULL as ACE_GATE_FULL,
    GATE_BLOCKED as ACE_GATE_BLOCKED,
    GATE_REDUCED as ACE_GATE_REDUCED,
    ace_gate_mode,
    position_in_family,
)
from src.daemon.common import (
    PROJECT_ROOT,
    SCHED_AFTERNOON_CLOSE,
    SCHED_CANCEL_BUY_ORDERS,
    SCHED_EXIT_POV_HANDOFF,
    TIMEOUT_COMBINED_PLAN_STEP,
    _load_calendar,
    _ts_code_aliases,
    _pipeline_paused,
    _resume_pipeline_after_trade,
    is_trade_day,
    logger,
    prev_n_trade_days,
    run_script,
    to_float,
    to_int,
)
from src.daemon.state import (
    _EXIT_ONLY_LEGS,
    _position_manual_exit_only,
    _pov_load_state,
    _l_load_state,
    load_pending_buys,
    load_positions,
)


def st_open_forbidden(ts_code: str, name: Any) -> bool:
    """ST/风险警示股全局禁买闸（2026-07-23 用户铁律：无论如何不允许开仓）。

    判据=名字带ST/退（*ST/ST/退市整理；A股正常中文名不含这些字样，零误伤）。
    信号层照常生成计划（保持与回测口径的对照透明），本闸插在 daemon 全部5个
    BUY 委托出口，是最后一道拦截。
    """
    text = str(name or "")
    return ("ST" in text.upper()) or ("退" in text)


def active_strategy_mode() -> int:
    try:
        config = load_json_config(PROJECT_ROOT / "config" / "config.json")
        return int(config.get("active_strategy_profile", {}).get("mode", 1))
    except Exception:
        return 1


def _expected_signal_date() -> datetime.date:
    """当前时刻应当持有的最新信号日期。
    收盘后（>=15:10 且交易日）→ 今天；其余时间 → 上一个交易日。
    """
    now_bj = now_beijing()
    today = today_beijing()
    if is_trade_day(today) and now_bj.time() >= datetime.time(15, 10):
        return today
    return prev_n_trade_days(today, 1)


def _has_signal_for_date(date: datetime.date) -> bool:
    """指定日期的 planned_orders 文件是否存在（文件名含该日期的8位数字）。"""
    import re as _re
    date_str = date.strftime("%Y%m%d")
    pattern = str(PROJECT_ROOT / "reports" / "paper_trade" / "ab_filtered_daily_ops" / "*_planned_orders.csv")
    for f in glob.glob(pattern):
        m = _re.search(r"\d{8}", Path(f).stem)
        if m and m.group() == date_str:
            return True
    return False


def _date_in_scored(target_date: datetime.date) -> bool:
    """检查实盘打分表是否包含 target_date 的记录（不导入 pandas）。"""
    path = _prefer_live_processed_path("live_limit_up_fill_scored.csv", "limit_up_fill_scored.csv")
    return _date_in_csv(path, target_date, "trade_date")


def _prefer_live_processed_path(live_name: str, fallback_name: str) -> Path:
    live_path = PROJECT_ROOT / "data" / "processed" / live_name
    if live_path.exists():
        return live_path
    fallback_path = Path(fallback_name)
    if fallback_path.is_absolute():
        return fallback_path
    if len(fallback_path.parts) > 1:
        return PROJECT_ROOT / fallback_path
    return PROJECT_ROOT / "data" / "processed" / fallback_path


def _csv_readiness(path: Path, signal_date: str, required_columns: list[str]) -> dict[str, Any]:
    """轻量检查某个因子文件是否包含信号日数据和必需字段。"""
    result: dict[str, Any] = {
        "path": str(path),
        "exists": path.exists(),
        "rows": 0,
        "missing_columns": [],
        "ok": False,
        "data_available_false": None,
    }
    if not path.exists():
        result["missing_columns"] = required_columns
        return result
    try:
        import pandas as pd

        header = pd.read_csv(path, nrows=0).columns.tolist()
        missing = [c for c in required_columns if c not in header]
        result["missing_columns"] = missing
        if "trade_date" not in header:
            return result
        usecols = sorted(set(["trade_date", "data_available", *required_columns]) & set(header))
        data = pd.read_csv(path, usecols=usecols, dtype={"trade_date": str}, low_memory=False)
        day = data[data["trade_date"].astype(str).eq(signal_date)].copy()
        result["rows"] = int(len(day))
        if "data_available" in day.columns and len(day) > 0:
            available = day["data_available"].astype(str).str.lower().isin({"true", "1", "1.0"})
            result["data_available_false"] = int((~available).sum())
        result["ok"] = len(day) > 0 and not missing
        return result
    except Exception as exc:  # noqa: BLE001
        result["error"] = str(exc)
        return result


def _date_in_csv(path: Path, target_date: datetime.date, date_column: str = "trade_date") -> bool:
    """流式检查 CSV 是否包含目标交易日，避免为了启动审计读取大文件。"""
    if not path.exists():
        return False
    target_str = target_date.strftime("%Y%m%d")
    try:
        with path.open(encoding="utf-8-sig") as f:
            header = [column.strip().strip('"') for column in f.readline().strip().split(",")]
            if date_column not in header:
                return False
            idx = header.index(date_column)
            for line in f:
                parts = line.split(",")
                if len(parts) > idx:
                    td = parts[idx].strip().strip('"').replace("-", "")[:8]
                    if td == target_str:
                        return True
    except Exception:
        pass  # 可以忽略：读不了按没有这一天处理，调用方按数据未就绪（fail-closed）
    return False


def _checklist_data_quality_blocked(target_date: datetime.date) -> bool:
    """检查目标日期 A/C checklist 是否因数据质量不足被阻断。"""
    import re as _re
    path_pattern = str(
        PROJECT_ROOT
        / "reports"
        / "paper_trade"
        / "ab_filtered_daily_ops"
        / "*_checklist.csv"
    )
    target_str = target_date.strftime("%Y%m%d")
    for f in glob.glob(path_pattern):
        m = _re.search(r"\d{8}", Path(f).stem)
        if not m or m.group() != target_str:
            continue
        try:
            import pandas as pd

            checklist = pd.read_csv(f, dtype={"signal_date": str}, low_memory=False)
        except Exception:
            continue
        if checklist.empty or "operation_status" not in checklist.columns:
            continue
        operation_status = checklist["operation_status"].fillna("").astype(str)
        selection_status = checklist.get("selection_status", pd.Series("", index=checklist.index)).fillna("").astype(str)
        if (
            operation_status.eq("DATA_QUALITY_BLOCKED").any()
            or selection_status.eq("LIMIT_DATA_QUALITY_NOT_COMPATIBLE").any()
        ):
            return True
    return False


_sig_day_amount_cache: dict = {}


def _signal_day_amount(ts_code: str, signal_date: str) -> float:
    """信号日成交额（元）；0表示数据缺失，由调用方按fail-closed门禁处理。"""
    key = str(signal_date)
    if key not in _sig_day_amount_cache:
        try:
            import pandas as pd
            path = PROJECT_ROOT / "data" / "raw" / "daily" / f"{key}.csv"
            _sig_day_amount_cache[key] = (
                pd.read_csv(path).set_index("ts_code")["amount"] if path.exists() else None
            )
        except Exception:
            _sig_day_amount_cache[key] = None
    ser = _sig_day_amount_cache[key]
    try:
        if ser is not None and ts_code in ser.index:
            return float(ser.loc[ts_code]) * 1000.0   # 日线amount单位为千元
    except Exception:
        pass  # 可以忽略：查不到按缺失返回0，调用方按fail-closed处理
    return 0.0


def framework_from_config(config: dict[str, Any] | None = None) -> str:
    """组合框架开关（现行 ace_m / 新框架 ace_m_l）；配置读不了按现行（不会意外打开新框架）。"""
    from src.portfolio_ace_m import portfolio_framework

    if config is None:
        try:
            config = load_json_config(PROJECT_ROOT / "config" / "config.json")
        except Exception as exc:
            logger().error("读取组合框架开关失败，按现行ACE+M：%s", exc)
            config = {}
    return portfolio_framework(config)


L_SIGNAL_RECENT_PATH = PROJECT_ROOT / "reports" / "strategy_l" / "l_signals_recent.json"


def _l_plan_signal(today_str: str, *, path: Path | None = None, calendar_loader=None) -> dict[str, Any] | None:
    from src.rolling_signal_store import latest_signal_for_buy_date
    from src.strategy_l import L_VERSION

    signal = latest_signal_for_buy_date(path or L_SIGNAL_RECENT_PATH, today_str)
    if not signal:
        return None
    if str(signal.get("l_version", "")) != L_VERSION:
        logger().error("L信号版本%s与正式版本%s不一致，按fail-closed今日L不开仓。", signal.get("l_version", ""), L_VERSION)
        return None
    open_days, _ = (calendar_loader or _load_calendar)()
    previous = max((day for day in open_days if day < today_str), default="")
    if today_str not in open_days or not previous or str(signal.get("signal_date", "")) != previous:
        logger().error("L信号日与交易日历不符，今日L不开仓。")
        return None
    if str(signal.get("status", "")) != "SIGNAL_READY" or not str(signal.get("ts_code", "")):
        return None
    if not isinstance(signal.get("l_allowed", False), bool):
        logger().error("L自身停手状态异常，今日L不开仓。")
        return None
    from src.candidate_risk import candidate_reason
    reason = candidate_reason("L", signal["ts_code"], previous, today_str)
    if reason:
        logger().warning("L首选 %s %s，不递补。", signal["ts_code"], reason)
        return None
    return signal


def _l_live_enabled(config: dict[str, Any]) -> bool:
    return (
        framework_from_config(config) == FRAMEWORK_ACE_M_L
        and str(config.get("trade_mode", "")).lower() == "live"
        and bool(config.get("broker_adapter_enabled"))
        and bool(config.get("qmt_enabled"))
        and bool((config.get("strategy_l", {}) or {}).get("enabled", True))
    )


def _ac_l_positions_match(day: str, ace_leg: str, ace_code: str, l_code: str, held: list) -> bool:
    """同日同票的已成交分片不算旧仓。A 可与不冲突的 M 旧仓并存，C 动态分仓必须无旧仓。"""
    ace_codes, l_codes = _ts_code_aliases(ace_code), _ts_code_aliases(l_code)
    for pos in held:
        if str(pos.get("status", "")).lower() not in {"open", "sell_pending"}:
            continue
        aliases = _ts_code_aliases(pos.get("ts_code", ""))
        leg = str(pos.get("strategy_leg", "")).strip().upper()
        if leg == "M" and ace_leg == "A":
            if aliases & (ace_codes | l_codes):
                return False
            continue
        if str(pos.get("buy_date", "")) != day:
            return False
        if not ((leg == ace_leg and aliases & ace_codes) or (leg == "L" and aliases & l_codes)):
            return False
    return True


def _al_split_eligible(day: str, a_code: str, signal: dict[str, Any] | None, held: list) -> bool:
    if not signal or st_open_forbidden(signal.get("ts_code", ""), signal.get("name", "")):
        return False
    l_code = str(signal.get("ts_code", "")).upper().strip()
    return (al_joint_plan(ace_leg="A", ace_code=a_code, l_code=l_code)
            and _ac_l_positions_match(day, "A", a_code, l_code, held))


def _cl_split_eligible(day: str, c_code: str, signal: dict[str, Any] | None, held: list) -> bool:
    """调用方须先核验 C 正式买单及两份计划的信号日，不能按是否成交决定分仓。"""
    if not signal or signal.get("l_allowed") is not True:
        return False
    l_code = str(signal.get("ts_code", "")).upper().strip()
    return (cl_joint_plan(ace_leg="C", ace_code=c_code, l_code=l_code)
            and not st_open_forbidden(l_code, signal.get("name", ""))
            and _ac_l_positions_match(day, "C", c_code, l_code, held))


class AllocationError(ValueError):
    """定仓依据不完整或与已委托记录冲突。仅拒绝本次开仓，不重置券商连接。"""


def _cl_plan_preference(day: str, c_code: str, signal: dict[str, Any] | None, held: list, mode: str) -> str:
    if mode != ACE_GATE_FULL or not _cl_split_eligible(day, c_code, signal, held):
        return ""
    from src.portfolio_ace_m import cl_preference_from_plan

    # 只核实本次已读入的 L 计划。缺失或损坏由调用方拦截，不能当作有效平局。
    try:
        return cl_preference_from_plan(signal, str(signal.get("signal_date", "")), day)
    except ValueError as exc:
        raise AllocationError(str(exc)) from exc


def _ac_allocation(row, day: str) -> dict[str, Any]:
    """A/C 随委托和 POV 落盘。保留旧 al_allocation、a_code 键，旧版无 leg 的记录只认 A。"""
    leg = str(row.get("strategy_leg", "")).strip().upper()
    if leg not in AC_LEGS:
        return {}
    allocation = {"day": day, "leg": leg, "a_code": str(row.get("ts_code", "")),
                  "signal_date": str(row.get("signal_date", "")).split(".")[0],
                  "l_code": str(row.get("live_joint_l_code", "")), "cl_preference": str(row.get("live_cl_preference", "")),
                  "allowed": bool(row.get("live_l_self_allowed", False)),
                  "target": float(row.get("live_target_amount", 0.0)), "hard": float(row.get("live_hard_cap_amount", 0.0))}
    if leg == "A" and row.get("live_a_turnover") == "LIMIT":
        allocation.update(a_turnover="LIMIT", a_reserved=float(row["live_a_reserved"]))
    if leg == "C" and row.get("live_c_risk") == "LIMIT":
        allocation.update(c_risk="LIMIT", c_reserved=float(row["live_c_reserved"]))
    return allocation


def _a_requires_limit(row, day, locked):
    from src.a_turnover import a_turnover_limited

    signal = str(row.get("signal_date", "")).split(".")[0]
    code = str(row.get("ts_code", ""))
    if locked and (locked.get("day") != day or locked.get("leg", "A") != "A"
                   or locked.get("signal_date") != signal
                   or not _ts_code_aliases(locked.get("a_code", "")) & _ts_code_aliases(code)):
        raise AllocationError("A 定仓与信号日、行动日或标的不符")
    if locked.get("a_turnover") == "LIMIT":
        return True
    try:
        return a_turnover_limited(PROJECT_ROOT / "data" / "raw", _load_calendar()[0], signal, day, code)
    except Exception as exc:
        raise AllocationError(f"A 缩量判定无法核实，暂停本票买入 {code} {exc}") from exc


def _a_plan_limited(orders, day, config, locked, account, hard_pct):
    # 已被停手、连亏或余量压到上限之内时，不增加行情依赖。
    active = locked.get("a_turnover") == "LIMIT"
    if not active and (not config.get("a_turnover_limit_enabled") or hard_pct <= A_TURNOVER_LIMIT_PCT):
        return False
    if "strategy_leg" not in orders:
        if active:
            raise AllocationError("已锁定 A 缩量限仓，计划缺少策略")
        return False
    selected = orders[orders.strategy_leg.astype(str).str.upper().eq("A") & orders.side.astype(str).str.upper().eq("BUY")]
    if selected.empty and not active:
        return False
    if len(selected) != 1 or len(orders) != 1:
        raise AllocationError("A 缩量核对要求唯一的开仓计划")
    if not _a_requires_limit(selected.iloc[0], day, locked):
        return False
    equity = float(getattr(account, "total_asset", 0.0) or 0.0)
    if not math.isfinite(equity) or equity <= 0:
        raise AllocationError("A 缩量限仓缺少有效的账户总资产")
    return True


def _c_risk_limited(row, day: str, config: dict, locked: dict, *, preview=False) -> bool:
    """只认当日、同票、同信号日的外部核实结果。已受理的限仓不能随报告刷新而解锁。"""
    leg = str(row.get("strategy_leg", "")).strip().upper()
    if locked.get("leg") == "C" and leg != "C":
        raise AllocationError("C 定仓与待执行的策略不一致")
    if leg != "C":
        return False
    limited = locked.get("c_risk") == "LIMIT"
    if config.get("c_risk_enabled", config.get("trade_mode") == "live") is False and not limited:
        return False
    if locked and (locked.get("leg") != leg or locked.get("day") != day
                   or not _ts_code_aliases(locked.get("a_code", "")) & _ts_code_aliases(row.get("ts_code", ""))
                   or str(row.get("signal_date", "")).split(".")[0] != locked.get("signal_date")):
        raise AllocationError("C 风险核对与已锁定的日期或标的不符")
    try:
        from src.c_risk import c_risk_detail
        level, _ = c_risk_detail(dict(row, strategy_leg=leg), day, config, preview=preview)
    except Exception as exc:
        raise AllocationError("C 风险核对异常，禁止买入") from exc
    if level not in ("NORMAL", "LIMIT"):
        raise AllocationError(f"C 风险核对为 {level}，禁止买入 {row.get('ts_code', '')}")
    return limited or level == "LIMIT"


def _blocked_c_aliases(day: str, config: dict) -> set[str]:
    """已被 C 风险排除的标的，当天不能通过 L/M 另行买入。"""
    if not config.get("c_risk_enabled"):
        return set()
    from src.c_risk import blocked_c_code
    banned = _ts_code_aliases(blocked_c_code(day, config))
    # 请求文件自身丢失、损坏、错票时仍有组合决策记录。只读当天、明确指向 C 的阻断，
    # 不把 A/C 统一门禁或普通的未入选候选扩展成对 L/M 的禁买。
    if day == today_beijing().strftime("%Y%m%d"):
        combined = read_cached_combined_decisions()
        if combined is not None and combined[0] is not None:
            for _, row in combined[0].iterrows():
                if row.get("action") == "BLOCK_ABC_BUY" and str(row.get("strategy_leg", "")).strip().upper() == "C":
                    banned.update(_ts_code_aliases(row.get("ts_code", "")))
    return banned


def _c_plan_limited(orders, day: str, config: dict, locked: dict, account, *, preview=False) -> bool:
    """限制定仓的入口，防止多张计划共用一个单票上限。"""
    if (config.get("c_risk_enabled", config.get("trade_mode") == "live") is False and locked.get("c_risk") != "LIMIT") or "strategy_leg" not in orders:
        return False
    selected = orders[orders["strategy_leg"].astype(str).str.strip().str.upper() == "C"]
    if "side" in selected:
        selected = selected[selected["side"].astype(str).str.strip().str.upper() == "BUY"]
    if selected.empty:
        return False
    if len(orders) != 1:
        raise AllocationError("C 风险核对要求唯一的开仓计划")
    if not _c_risk_limited(selected.iloc[0], day, config, locked, preview=preview):
        return False
    asset = float(getattr(account, "total_asset", 0.0) or 0.0)
    if not math.isfinite(asset) or asset <= 0:
        raise AllocationError("C 限仓缺少有效的账户总资产，禁止按可用现金替代")
    return True


def _checked_ac_order_cap(row, day: str, config: dict, locked: dict, snapshot, target, hard, current) -> float | None:
    """发单前复查。旧版或损坏的超限持久化订单一律不补挂，不退回普通仓位。"""
    if locked.get("a_turnover") == "LIMIT" or (
            config.get("a_turnover_limit_enabled") and str(row.get("strategy_leg", "")).upper() == "A"
            and hard > snapshot * A_TURNOVER_LIMIT_PCT):
        if str(row.get("strategy_leg", "")).upper() != "A":
            raise AllocationError("A 缩量定仓与待执行的策略不符")
        if _a_requires_limit(row, day, locked):
            if (locked.get("a_turnover") != "LIMIT"
                    or not all(math.isfinite(x) and x > 0 for x in (snapshot, target, hard, current))
                    or target > hard + 1e-6 or hard > snapshot * A_TURNOVER_LIMIT_PCT + 1e-6
                    or not hard <= float(locked.get("hard", 0.0)) + 1e-6
                    or not target <= float(locked.get("target", 0.0)) + 1e-6):
                raise AllocationError("A 缩量限仓快照缺失、超限或与原定仓不符，禁止买入")
            return hard
    if not _c_risk_limited(row, day, config, locked):
        return None
    if (locked.get("c_risk") != "LIMIT"
            or not all(math.isfinite(x) and x > 0 for x in (snapshot, target, hard, current))
            or target > hard + 1e-6 or hard > snapshot * C_RISK_LIMIT_PCT + 1e-6
            or hard > float(locked.get("hard", 0.0)) + 1e-6):
        raise AllocationError("C 风险限仓快照缺失、超限或与原定仓不符，禁止买入")
    return min(hard, snapshot * C_RISK_LIMIT_PCT, current * C_RISK_LIMIT_PCT)


def _locked_ac_allocation(day: str, *, pending=None) -> dict[str, Any]:
    """先读竞价受理记录，竞价对账清理后由当日 POV 记录延续同一资金决定。"""
    if day != today_beijing().strftime("%Y%m%d"):
        return {}
    for item in (load_pending_buys() if pending is None else pending):
        allocation = item.get("al_allocation") or {}
        if allocation.get("day") == day:
            return allocation
    state = _pov_load_state()
    if state.get("date") == day:
        for item in state.get("items", []):
            allocation = item.get("al_allocation") or {}
            if allocation.get("day") == day:
                return allocation
    return {}


def _ac_split_inputs(planned_orders, config, day: str, mode: str) -> tuple[str, bool, float, dict[str, Any], str]:
    """认当日正式 L 计划。先核对已锁定的资金，避免恢复时因计划更新扩大仓位。"""
    no_split = ("", False, 0.0, {}, "")
    if len(planned_orders) != 1:
        return no_split
    plan = planned_orders.iloc[0]
    if not _l_live_enabled(config):
        # L 停用也不能解除已受理的单票限仓。
        if config.get("a_turnover_limit_enabled") and str(plan.get("strategy_leg", "")).upper() == "A":
            return "", False, 0.0, _locked_ac_allocation(day), ""
        if (config.get("c_risk_enabled") and str(plan.get("strategy_leg", "")).strip().upper() == "C"
                and str(plan.get("side", "")).strip().upper() == "BUY"):
            return "", False, 0.0, _locked_ac_allocation(day), ""
        return no_split
    code = str(plan.get("ts_code", ""))
    leg = str(plan.get("strategy_leg", "")).upper()
    if (leg not in AC_LEGS or str(plan.get("side", "")).upper() != "BUY"
            or str(plan.get("planned_order_date", day)).split(".")[0] != day
            or st_open_forbidden(code, plan.get("name", ""))):
        return no_split
    locked = _locked_ac_allocation(day)
    if locked and (locked.get("leg", "A") != leg or not _ts_code_aliases(locked["a_code"]) & _ts_code_aliases(code)):
        raise AllocationError("A/C 已有当日不同策略或标的的定仓记录，禁止重复开仓")
    signal_date = str(plan.get("signal_date", "")).split(".")[0]
    if locked and leg == "C" and locked.get("signal_date") != signal_date:
        raise AllocationError("C 定仓记录与计划信号日不符，拒绝重建")
    committed = 0.0
    if day == today_beijing().strftime("%Y%m%d"):
        state = _l_load_state()
        if state.get("date") == day:
            for item in state.get("items", []):
                if not item.get("target_amount") or (leg == "A" and item.get("stage") == "select"):
                    continue
                committed = float(item["target_amount"])
                if _ts_code_aliases(item.get("ts_code", "")) & _ts_code_aliases(code):
                    raise AllocationError("L已定仓同一标的，拒绝后来出现的A/C计划重复买入")
                if leg == "A" and _ts_code_aliases(item.get("al_ace_code", "")) & _ts_code_aliases(code):
                    return str(item["ts_code"]), bool(item.get("l_allowed", False)), committed, locked, ""
                if leg == "C" and _ts_code_aliases(item.get("cl_ace_code", "")) & _ts_code_aliases(code):
                    preference = item.get("cl_preference")
                    if (preference not in CL_LEGS or item.get("signal_date") != signal_date
                            or (locked and (locked.get("cl_preference") != preference
                                            or not _ts_code_aliases(locked["l_code"]) & _ts_code_aliases(item["ts_code"])))):
                        raise AllocationError("C/L 已定仓记录缺失或冲突，禁止扩大仓位")
                    return str(item["ts_code"]), True, committed, locked, preference
                # L 已独立定仓，重建时仍给 L 留足金额，不重复扣除已成交部分。
                if not locked:
                    return "", False, committed, {}, ""
    if locked:
        preference = locked.get("cl_preference", "")
        if leg == "C" and locked["l_code"] and preference not in CL_LEGS:
            raise AllocationError("C/L 定仓记录缺少有效分仓方向，禁止扩大仓位")
        return locked["l_code"], locked["allowed"], committed, locked, preference
    signal = _l_plan_signal(day)
    if signal and signal_date == str(signal["signal_date"]):
        held = load_positions()
        if leg == "A" and _al_split_eligible(day, code, signal, held):
            return str(signal["ts_code"]), bool(signal.get("l_allowed", False)), committed, {}, ""
        if leg == "C":
            preference = _cl_plan_preference(day, code, signal, held, mode)
            if preference:
                return str(signal["ts_code"]), True, committed, {}, preference
    return "", False, committed, {}, ""


def loss_streak_multiplier_for(today_str: str, config: dict[str, Any] | None = None) -> float:
    """新框架连亏降仓：本系统最近连续2笔已平仓交易都亏损时，今天所有新开仓仓位×0.3；现行框架恒为1.0。

    读平仓记录失败时按降仓处理（fail-safe：宁可少买）。"""
    from src.portfolio_ace_m import FRAMEWORK_ACE_M_L, LOSS_STREAK_MULTIPLIER, loss_streak_multiplier
    from src.daemon.state import closed_trade_net_returns

    if config is None:
        try:
            config = load_json_config(PROJECT_ROOT / "config" / "config.json")
        except Exception as exc:
            logger().error("读取配置失败，连亏降仓按降仓处理：%s", exc)
            return LOSS_STREAK_MULTIPLIER
    if framework_from_config(config) != FRAMEWORK_ACE_M_L:
        return 1.0
    analysis = dict(config.get("analysis", {}) or {})
    try:
        returns = closed_trade_net_returns(
            today_str, commission_rate=float(analysis.get("commission_rate", 0.0003)),
            transfer_rate=float(analysis.get("transfer_fee_rate", 0.00001)),
            stamp_schedule=analysis.get("stamp_tax_schedule"),
            minimum_commission=float(analysis.get("minimum_commission", 5.0)))
    except Exception as exc:
        logger().error("读取已平仓记录失败，连亏降仓按降仓处理：%s", exc)
        return LOSS_STREAK_MULTIPLIER
    return loss_streak_multiplier(returns)


def _ace_gate_mode_for(action_date: str = "") -> str:
    """ACE今日执行模式：FULL(82.5%)/REDUCED(方案甲停手期20%)/BLOCKED(判定缺失等fail-closed)。"""
    day = str(action_date or today_beijing().strftime("%Y%m%d")).replace("-", "")[:8]
    try:
        from src.equity_curve_stop import live_gate

        config = load_json_config(PROJECT_ROOT / "config" / "config.json")
        return ace_gate_mode(live_gate(config, PROJECT_ROOT, day))
    except Exception as exc:
        logger().error("读取方案甲判定失败，ACE按fail-closed不开新仓：%s", exc)
        return ACE_GATE_BLOCKED


def _configured_exit_pov_handoff_time(live_cfg: dict[str, Any]) -> datetime.time:
    """读取卖出POV交接时刻；非法配置回退到锁定的14:53安全值。

    交接必须晚于14:40撤买单且早于14:55主平仓。这样配置可以成为唯一
    事实源，同时不会因拼写错误把POV延伸到主平仓窗口或提前抢占撤单通道。
    """
    raw = str(live_cfg.get("exit_pov_handoff_time", "") or "").strip()
    try:
        parsed = datetime.time.fromisoformat(raw)
    except (TypeError, ValueError):
        return SCHED_EXIT_POV_HANDOFF
    if parsed.tzinfo is not None:
        return SCHED_EXIT_POV_HANDOFF
    if not SCHED_CANCEL_BUY_ORDERS < parsed < SCHED_AFTERNOON_CLOSE:
        return SCHED_EXIT_POV_HANDOFF
    return parsed


def _has_premarket_close_plan() -> bool:
    for pos in load_positions():
        if _position_manual_exit_only(pos):
            continue
        status = str(pos.get("status", "")).lower()
        if status == "closed":
            continue
        if status == "sell_pending":
            return True
    return False


def _has_due_close_plan_now(assume_close_window: bool = False) -> bool:
    """现在是否存在需要执行的平仓计划。

    assume_close_window=True 由 14:55 的 job_afternoon 传入。返回 False 会让
    job_afternoon 里所有 `if close_plan_exists:` 保护的告警推送全部关闭，
    平仓失败变成静默事故（2026-08-12 即如此）。
    """

    today_str = today_beijing().strftime("%Y%m%d")
    now_time = now_beijing().time()
    for pos in load_positions():
        if _position_manual_exit_only(pos):
            continue
        status = str(pos.get("status", "")).lower()
        if status == "closed":
            continue
        planned_exit = str(pos.get("planned_exit_date", "99991231"))
        if status == "sell_pending":
            return True
        if planned_exit < today_str:
            return True
        if planned_exit == today_str and (
            assume_close_window or now_time >= SCHED_AFTERNOON_CLOSE
        ):
            return True
    return False


def _maybe_resume_pipeline_after_trade() -> None:
    if _pipeline_paused() and not _has_due_close_plan_now() and not _has_premarket_close_plan():
        _resume_pipeline_after_trade("未检测到仍需执行的平仓计划")


def _combined_paths_for_today() -> tuple[Path, Path]:
    today_str = today_beijing().strftime("%Y%m%d")
    base = PROJECT_ROOT / "reports" / "live_trade" / "combined"
    return (
        base / f"combined_decisions_{today_str}.csv",
        base / f"combined_planned_orders_{today_str}.csv",
    )


def read_cached_combined_decisions():
    """只读取今天已经生成的组合状态机文件，不重新运行脚本。

    09:20 集合竞价挂单必须快：计划在09:00已生成，09:20复核后只读缓存并下单，
    避免重新计算导致错过集合竞价排队时间。
    """
    try:
        import pandas as pd

        path, orders_path = _combined_paths_for_today()
        if not path.exists():
            logger().info("今日组合状态机缓存不存在：%s", path)
            return None
        decisions = pd.read_csv(path)
        if not decisions.empty and "action" in decisions.columns:
            action_summary = decisions["action"].astype(str).value_counts().to_dict()
            logger().info("读取今日组合状态机缓存：%s", action_summary)
        return decisions, orders_path
    except Exception as e:
        logger().error("读取今日组合状态机缓存失败：%s", e)
        return None


def _equity_curve_stop_block_reason(action_date: str) -> str:
    """方案甲停手门禁（只读）；返回空串=允许开仓，否则为停手原因。

    判定定义只在 src.equity_curve_stop；组合状态机与播报/核查共用同一结果，
    保证推送的明日计划、09:20/09:30真实下单和开仓核查三处口径一致。
    """

    try:
        from src.equity_curve_stop import live_gate

        config = load_json_config(PROJECT_ROOT / "config" / "config.json")
        check = live_gate(config, PROJECT_ROOT, str(action_date))
        # 2026-11-12 ACE+M：判定有效且明确停手时ACE按20%目标仓位照常开仓，不再算阻断；
        # 判定缺失/过期等fail-closed情形仍阻断。
        if check.allowed or ace_gate_mode(check) == ACE_GATE_REDUCED:
            return _close_data_block_reason(config, str(action_date))
        return check.reason
    except Exception as exc:
        return f"方案甲停手门禁读取失败，按fail-closed不开新仓：{exc}"


def _close_data_block_reason(config: dict[str, Any], action_date: str) -> str:
    """收盘数据核对（2026-12-10，src/close_data_check.py）已判定不通过时的原因；还在等核对或已通过返回空串。

    执行门禁（组合状态机、M）只要没核对通过就不开；播报这里只在结论已定时写“不开新仓”，
    收盘后到晚上等Tushare数据那几个小时，计划推送另写“待核对”一行，不把计划说成已取消。
    """
    from src.close_data_check import close_data_gate

    gate = close_data_gate(config, PROJECT_ROOT, action_date)
    return gate["reason"] if (not gate["allowed"] and gate["decided"]) else ""


def load_combined_decisions():
    try:
        import pandas as pd
        ok = run_script("run_combined_live_plan.py", timeout=TIMEOUT_COMBINED_PLAN_STEP)
        if not ok:
            return None
        today_str = today_beijing().strftime("%Y%m%d")
        path = PROJECT_ROOT / "reports" / "live_trade" / "combined" / f"combined_decisions_{today_str}.csv"
        orders_path = PROJECT_ROOT / "reports" / "live_trade" / "combined" / f"combined_planned_orders_{today_str}.csv"
        if not path.exists():
            logger().error("组合状态机决策文件不存在：%s", path)
            return None
        decisions = pd.read_csv(path)
        if not decisions.empty and "action" in decisions.columns:
            action_summary = decisions["action"].astype(str).value_counts().to_dict()
            logger().info("组合状态机决策：%s", action_summary)
            for _, row in decisions.iterrows():
                logger().info(
                    "  组合决策明细：%s/%s %s %s  原因：%s",
                    row.get("strategy_leg", ""),
                    row.get("action", ""),
                    row.get("ts_code", ""),
                    row.get("name", ""),
                    row.get("reason", ""),
                )
        return decisions, orders_path
    except Exception as e:
        logger().error("读取组合状态机决策失败：%s", e)
        return None


def _execute_orders_drop_t2_close_sells(tag, allow_t2_close_sell_now, planned_orders, pd, log):
    """去掉T2收盘卖计划（只允许14:55平仓流程执行）（从 _execute_orders_inprocess 拆出，语句原样）。"""
    if not allow_t2_close_sell_now and {"side", "planned_action"}.issubset(planned_orders.columns):
        side_text = planned_orders["side"].astype(str).str.upper()
        action_text = planned_orders["planned_action"].astype(str).str.upper()
        risk_text = (
            planned_orders["risk_flags"].astype(str).str.upper()
            if "risk_flags" in planned_orders.columns
            else pd.Series("", index=planned_orders.index)
        )
        t2_close_sell = (
            side_text.eq("SELL")
            & (
                action_text.eq("PLAN_SELL_T2_CLOSE")
                | action_text.eq("PLAN_SELL_D_T2_CLOSE")  # 旧版卖单也须经过收盘平仓门禁
                | action_text.eq("PLAN_SELL_L_T2_CLOSE")
                | risk_text.str.contains("E_SELL_T2_CLOSE", na=False)  # 旧版E卖单（E 2026-12-18删除）同样只走收盘平仓
                | risk_text.str.contains("L_SELL_T2_CLOSE", na=False)
            )
        )
        if t2_close_sell.any():
            skipped = planned_orders[t2_close_sell]
            for _, row in skipped.iterrows():
                log.warning(
                    "⏸️ [%s] 跳过T2收盘卖计划：%s %s planned_action=%s。该类订单只允许14:55平仓流程执行。",
                    tag,
                    row.get("ts_code", ""),
                    row.get("name", ""),
                    row.get("planned_action", ""),
                )
            planned_orders = planned_orders[~t2_close_sell].copy()
    return planned_orders


def _exclude_retired_buy_orders(orders):
    """旧计划仅保留卖出行，实盘和模拟预览都不能再开退役策略的仓。"""
    if "strategy_leg" not in orders.columns or "side" not in orders.columns:
        return orders
    retired = orders["strategy_leg"].astype(str).str.strip().str.upper().isin(_EXIT_ONLY_LEGS)
    blocked = retired & orders["side"].astype(str).str.strip().str.upper().eq("BUY")
    if not blocked.any():
        return orders
    logger().warning("已拦截旧计划中 %d 条退役策略买单。", int(blocked.sum()))
    return orders[~blocked].copy()


def _combined_action_rows(decisions, action: str):
    """旧版组合缓存不得触发退役策略开仓或重启后的延迟补买。"""
    matches = decisions["action"].astype(str).eq(action)
    if "strategy_leg" in decisions.columns:
        matches &= ~decisions["strategy_leg"].astype(str).str.strip().str.upper().isin(_EXIT_ONLY_LEGS)
    return decisions[matches]


def has_combined_action(decisions, action: str) -> bool:
    if decisions is None or decisions.empty or "action" not in decisions.columns:
        return False
    return not _combined_action_rows(decisions, action).empty


MODE1_OPEN_ACTION_PRIORITY = (
    "ALLOW_ABC_BUY_PREVIEW",
)


def _combined_open_action_for_current_mode(decisions) -> str:
    """返回当前模式唯一可执行的正式开仓动作，供09:20与09:30共同使用。

    决策表异常地同时出现多条ALLOW时仍只取腿序最前的一条，避免同一资金被
    多个执行入口重复消费。当前固定按A>C；C与A共用
    ALLOW_ABC_BUY_PREVIEW动作和同一计划单执行通道。
    """

    return next(
        (action for action in MODE1_OPEN_ACTION_PRIORITY if has_combined_action(decisions, action)),
        "",
    )


OPEN_ACTION_LEG_PRIORITY: dict[str, tuple[str, ...]] = {
    "ALLOW_ABC_BUY_PREVIEW": AC_LEGS,
}


def _select_unique_buy_order_for_action(
    orders,
    open_action: str,
    *,
    context: str,
):
    """把正式动作收敛为唯一策略腿、唯一BUY行；异常计划一律fail-closed。"""

    if orders is None or orders.empty:
        logger().error("%s：组合计划为空。", context)
        return orders.iloc[0:0].copy() if orders is not None else orders
    required = {
        "side",
        "strategy_leg",
        "ts_code",
        "signal_date",
        "planned_order_date",
        "planned_action",
    }
    missing = sorted(required - set(orders.columns))
    if missing:
        logger().error("%s：组合计划缺少字段%s，禁止开仓。", context, missing)
        return orders.iloc[0:0].copy()
    leg_priority = OPEN_ACTION_LEG_PRIORITY.get(open_action, ())
    if not leg_priority:
        logger().error("%s：未知正式开仓动作%s，禁止开仓。", context, open_action)
        return orders.iloc[0:0].copy()
    buys = orders[
        orders["side"].astype(str).str.upper().eq("BUY")
    ].copy()
    today_str = today_beijing().strftime("%Y%m%d")
    planned_date = (
        buys["planned_order_date"].astype(str).str.strip().str.split(".").str[0]
    )
    planned_action = buys["planned_action"].astype(str).str.strip().str.upper()
    signal_date = buys["signal_date"].astype(str).str.strip().str.split(".").str[0]
    contract_ok = (
        planned_date.eq(today_str)
        & planned_action.eq("PLAN_BUY_T1_OPEN")
        & signal_date.str.fullmatch(r"\d{8}", na=False)
        & signal_date.lt(planned_date)
    )
    invalid = buys[~contract_ok]
    if not invalid.empty:
        detail = "；".join(
            f"{row.get('strategy_leg', '')}/{row.get('ts_code', '')} "
            f"signal={row.get('signal_date', '')} "
            f"plan={row.get('planned_order_date', '')} "
            f"action={row.get('planned_action', '')}"
            for _, row in invalid.iterrows()
        )
        logger().critical(
            "🛑 %s：BUY计划日期/动作契约不合法（today=%s；%s），本轮全部拒绝。",
            context,
            today_str,
            detail,
        )
        return orders.iloc[0:0].copy()
    leg_text = buys["strategy_leg"].astype(str).str.upper()
    for leg in leg_priority:
        selected = buys[leg_text.eq(leg)].copy()
        if selected.empty:
            continue
        if len(selected) != 1:
            codes = "、".join(selected["ts_code"].astype(str).tolist())
            logger().critical(
                "🛑 %s：正式动作%s对应策略%s却有%d条BUY（%s），违反串行单仓，"
                "本轮全部拒绝。",
                context,
                open_action,
                leg,
                len(selected),
                codes,
            )
            return orders.iloc[0:0].copy()
        from src.candidate_risk import candidate_reason
        row = selected.iloc[0]
        reason = candidate_reason(leg, row["ts_code"], row["signal_date"], today_str)
        if reason:
            logger().warning("%s：%s %s %s。", context, leg, row["ts_code"], reason)
            return orders.iloc[0:0].copy()
        return selected
    logger().error(
        "%s：正式动作%s没有匹配策略腿%s的BUY行，禁止开仓。",
        context,
        open_action,
        "/".join(leg_priority),
    )
    return orders.iloc[0:0].copy()


def has_open_local_position(family: str | None = None) -> bool:
    """family=None 含全部策略（含M）；"ACE" 只看A/C（E、D等历史仓位也受保护）；"M" 只看M。"""
    return any(
        str(p.get("status", "")).lower() in {"open", "sell_pending"} and position_in_family(p, family)
        for p in load_positions()
    )


def has_position_bought_today(family: str | None = None) -> bool:
    """今日已有买入成交的持仓——09:20/09:30 防重复买入的正确判据。

    该函数只识别“今天这笔开仓是否已成交”，供集合竞价/POV同一笔防重使用。
    旧仓是否阻断新开仓由 _broker_has_preexisting_strategy_position 单独负责，
    两种身份不能混用，否则会误伤当日POV部分成交后的继续拆单。"""
    today = today_beijing().strftime("%Y%m%d")
    return any(
        str(p.get("status", "")).lower() in {"open", "sell_pending"}
        and str(p.get("buy_date", "")) == today
        and position_in_family(p, family)
        for p in load_positions()
    )


def _limit_up_pct_for_stock(ts_code: str, name: str = "") -> float:
    """按A股交易板块估算涨停幅度，供QMT未返回upper_limit时兜底。

    这里不用卖一/卖五替代涨停价。盘前预挂的目标是尽量贴近回测的
    “T+1按涨停价排队/成交”口径，QMT行情缺涨停价时只能用昨收价估算。
    幅度按现行交易规则（规则在 src.market_rules.price_limit_pct；2026-11-15 前这里另写一份，
    ST一律按5%，现行规则主板风险警示股是10%。系统不买ST股票，非ST股票的结果不变）。
    """
    return float(price_limit_pct(ts_code, name=str(name)) or 0.10)


def _round_stock_price(value: float) -> float:
    """A股价格保留2位小数，使用四舍五入到分，避免Python round的银行家舍入。"""
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _ceil_stock_price(value: float) -> float:
    """把卖出价格下限向上取到0.01元，确保申报价不会低于精确笼子边界。"""
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_CEILING))


def _find_local_prev_close(ts_code: str, signal_date: str = "") -> tuple[float, str]:
    """从收盘流水线数据中读取上一交易日收盘价，供T+1涨停价估算兜底。

    优先使用 live_limit_up_fill_scored/live_limit_up_merged，因为它们是实盘收盘
    流水线生成的轻量文件；再兜底 daily_merged_by_date/{signal_date}.csv。
    """
    import pandas as pd

    code = str(ts_code)
    date_s = str(signal_date or "").strip()
    candidates: list[tuple[Path, str]] = [
        (PROJECT_ROOT / "data" / "processed" / "live_limit_up_fill_scored.csv", "live_limit_up_fill_scored.close"),
        (PROJECT_ROOT / "data" / "processed" / "live_limit_up_merged.csv", "live_limit_up_merged.close"),
    ]
    if date_s:
        candidates.append((
            PROJECT_ROOT / "data" / "processed" / "daily_merged_by_date" / f"{date_s}.csv",
            f"daily_merged_by_date/{date_s}.close",
        ))
    for path, source in candidates:
        if not path.exists():
            continue
        try:
            df = pd.read_csv(path, dtype={"ts_code": str, "trade_date": str})
            if "ts_code" not in df.columns or "close" not in df.columns:
                continue
            sub = df[df["ts_code"].astype(str).eq(code)]
            if date_s and "trade_date" in sub.columns:
                sub = sub[sub["trade_date"].astype(str).eq(date_s)]
            if sub.empty:
                continue
            close = float(sub.iloc[-1].get("close", 0.0) or 0.0)
            if close > 0:
                return close, source
        except Exception as e:
            logger().warning("读取本地昨收价失败：%s %s", path, e)
    return 0.0, ""


def _estimate_limit_up_price(quote: Any, ts_code: str, name: str = "") -> float:
    """QMT未给涨停价时，用昨收价估算涨停价；没有昨收价则返回0。"""
    if not quote:
        return 0.0
    pre_close = float(
        getattr(quote, "pre_close", 0.0)
        or getattr(quote, "last_close", 0.0)
        or getattr(quote, "prev_close", 0.0)
        or 0.0
    )
    if pre_close <= 0:
        return 0.0
    return _round_stock_price(pre_close * (1 + _limit_up_pct_for_stock(ts_code, name)))


def _latest_planned_orders_signal_date() -> str:
    """最新 planned_orders 文件名里的信号日期；无文件返回空串。"""
    try:
        import re as _re

        dates = []
        for f in glob.glob(str(PROJECT_ROOT / "reports/paper_trade/ab_filtered_daily_ops/*_planned_orders.csv")):
            m = _re.search(r"_(\d{8})_planned_orders\.csv$", f)
            if m:
                dates.append(m.group(1))
        return max(dates) if dates else ""
    except Exception:
        return ""


def explain_reject_reasons(row: Any) -> str:
    raw = str(row.get("reject_reasons", "") or "")
    if not raw:
        return "未知原因，请查看 qmt_live_order_preview.csv"
    side = str(row.get("side", "")).upper()
    ts_code = str(row.get("ts_code", ""))
    quantity = to_int(row.get("quantity", 0))
    estimated_amount = to_float(row.get("estimated_live_amount", 0.0))
    available_cash = to_float(row.get("available_cash", 0.0))
    total_asset = to_float(row.get("total_asset", 0.0))
    current_market_value = to_float(row.get("current_market_value", 0.0))
    last_price = to_float(row.get("last_price", 0.0))
    max_cfg = load_json_config(PROJECT_ROOT / "config" / "config.json").get("live_trade", {})
    max_position_pct = float(max_cfg.get("max_position_pct", ACE_FULL_HARD_CAP_PCT))
    max_total_position_pct = float(max_cfg.get("max_total_position_pct", ACE_FULL_TARGET_PCT))
    effective_total_position_pct = to_float(
        row.get("effective_total_position_pct", max_total_position_pct),
        max_total_position_pct,
    )
    max_single_order_amount = float(max_cfg.get("max_single_order_amount", 100000))

    parts = []
    for code in [item for item in raw.split("|") if item]:
        if code == "OUTSIDE_TRADING_TIME":
            if side == "BUY":
                parts.append(f"不在允许交易时间内；BUY 允许 09:15-14:56，09:15前或14:56后会被拒")
            else:
                parts.append(f"不在允许交易时间内；SELL 允许 09:15-11:30、13:00-15:00")
        elif code == "EXCEED_POSITION_PCT":
            cap = total_asset * max_position_pct
            parts.append(f"超过单票仓位上限：订单约{estimated_amount:.0f}元，上限={total_asset:.0f}×{max_position_pct:.1%}={cap:.0f}元")
        elif code == "EXCEED_TOTAL_POSITION_PCT":
            cap = total_asset * effective_total_position_pct - current_market_value
            parts.append(
                f"超过总仓位上限：订单约{estimated_amount:.0f}元，"
                f"当前口径上限{effective_total_position_pct:.1%}，剩余额度约{cap:.0f}元"
            )
        elif code == "INSUFFICIENT_CASH":
            parts.append(f"可用资金不足：订单约{estimated_amount:.0f}元，可用资金{available_cash:.0f}元")
        elif code == "EXCEED_SINGLE_ORDER_AMOUNT":
            parts.append(f"超过单笔金额上限：订单约{estimated_amount:.0f}元，要求小于{max_single_order_amount:.0f}元")
        elif code == "LIMIT_UP_BUY_REJECTED":
            parts.append(f"买入价接近涨停，按配置拒绝涨停买入；最新价{last_price:.2f}元")
        elif code == "LIMIT_DOWN_SELL_REJECTED":
            parts.append(f"卖出价接近跌停，按配置拒绝跌停卖出；最新价{last_price:.2f}元")
        elif code == "SELL_VOLUME_NOT_AVAILABLE":
            parts.append(f"可卖数量不足：计划卖{quantity}股，请核对QMT持仓可用数量")
        elif code == "EMPTY_OR_ZERO_QUANTITY":
            parts.append(f"委托数量为0：{ts_code} 经资金/风控缩单后不足一手")
        else:
            parts.append(code)
    return "；".join(parts)
