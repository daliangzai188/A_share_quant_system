"""实盘逐笔对账的组装：影子账回放、停手日、M候选单参照 → 对账结论。

收盘流水线⑬（``scripts/update_equity_curve_stop.py``）和QMT外的每日检查
（``qmt_external_checks.py``）都从这里进，保证两处口径一致；判定规则本身在
``src.review_triggers.alignment_triggers``。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

import pandas as pd

from src.equity_curve_stop import allowed_flags, gated_replay
from src.portfolio_ace_m import ACE_LEG_PRIORITY
from src.review_triggers import ReviewTrigger, alignment_triggers, check_failure_trigger, retired_leg_held_dates
from src.strategy_m_reference import MReference
from src.suspended_holding import DailySuspensions, slot_end


def plan_codes_by_date(legs: Mapping[str, pd.DataFrame], start: str, end: str) -> dict[str, set[str]]:
    """每个行动日A/C各腿计划过的全部股票（不管最后选了哪条腿、成没成交）。"""

    result: dict[str, set[str]] = {}
    for frame in legs.values():
        if frame is None or frame.empty or "action_date" not in frame.columns or "ts_code" not in frame.columns:
            continue
        dates = frame["action_date"].astype(str)
        rows = frame[dates.between(str(start), str(end))]
        for date, code in zip(rows["action_date"].astype(str), rows["ts_code"].astype(str)):
            result.setdefault(date, set()).add(code)
    return result


def _alignment_inputs(shadow: Mapping[str, Any], *, ma_window: int, lag: int):
    """停手日按正式影子净值（A/C）计算；E 2026-12-18 删除后不再拼旧 E 计划和旧停手参照。"""

    nav = shadow["nav"]
    flags = allowed_flags(nav.to_numpy(), ma_window=ma_window, lag=lag)
    stops = {str(day) for day, allowed in zip(nav.index, flags) if not allowed}
    return shadow, stops


def alignment_window_start(start: str, ac_start: str = "", ace_m_l_start: str = "") -> str:
    """逐笔对账的起始行动日。

    E 2026-12-18 删除（配置 review_triggers.ac_start_date=删除后第一个行动日）：回放里不再有 E，
    此前实盘的 E 成交和占资对不上，所以对账从删除生效日起；起始日也不得早于 ACE+M+L 生效日
    （新框架之前的 M 排序和停手口径已不再保留）。
    """

    effective = max(str(start or ""), str(ac_start or ""))
    transition = str(ace_m_l_start or "")
    if transition and effective < transition:
        raise ValueError("逐笔对账起始日%s早于ACE+M+L生效日%s：删除E后不再保留旧口径，请把ac_start_date设为删除E生效日"
                         % (effective, transition))
    return effective


def _without_plans_on(shadow: Mapping[str, Any], days: set[str]) -> Mapping[str, Any]:
    """去掉这些行动日的A/C计划：实盘开盘时还拿着已删除腿（E、D）旧仓，这些天ACE不开新仓。"""

    if not days:
        return shadow
    legs = {}
    for leg, frame in shadow["legs"].items():
        if frame is not None and not frame.empty and "action_date" in frame.columns:
            frame = frame.loc[~frame["action_date"].astype(str).isin(days)].copy()
        legs[leg] = frame
    return {**shadow, "legs": legs}


def _m_reference(raw_dir: Path | str | None, *, enabled: bool, sort_by: str):
    # 对账起点不早于ACE+M+L生效日（见 alignment_window_start），不再需要生效日前的成交额排序参照。
    if not enabled or raw_dir is None:
        return None
    return MReference(raw_dir, sort_by=sort_by)


def _c_archive_inputs(shadow, project_root):
    """只对实际归档的同日同票 C 作排除。保留原计划供 M/L 逐笔核对，不改影子账。"""

    if project_root is None:
        return shadow, {}, []
    from src.c_risk_history import archived_risks

    try:
        archive = archived_risks(project_root)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        # 坏档不能当作不买的依据。另报检查失效，照常对账并保留漏单告警。
        return shadow, {}, [check_failure_trigger("C公告风险凭据", exc)]
    blocked = {}
    for (day, code), decision in archive.items():
        if decision in ("BLOCK", "UNKNOWN"):
            blocked.setdefault(day, set()).add(code)
    if not blocked:
        return shadow, {}, []

    legs = dict(shadow["legs"])
    c, a = legs.get("C"), legs.get("A")
    # 先按原腿序选首选。其他日期、不同股票、A 已优先的计划都不因凭据消失。
    days = set()
    if c is not None and not c.empty:
        a_days = set(a["action_date"].astype(str)) if a is not None and not a.empty else set()
        days = {day for day, code in zip(c["action_date"].astype(str), c["ts_code"].astype(str))
                if day not in a_days and code in blocked.get(day, ())}
    if days:
        for leg in ACE_LEG_PRIORITY[ACE_LEG_PRIORITY.index("C"):]:
            frame = legs.get(leg)
            if frame is not None and not frame.empty:
                dates = frame["action_date"].astype(str)
                if dates[dates.isin(days)].duplicated().any():
                    raise ValueError(f"{leg}同一action_date存在多个未裁决计划")
                legs[leg] = frame.loc[~dates.isin(days)].copy()
        shadow = {**shadow, "legs": legs}
    return shadow, {"blocked_c_codes": blocked, "excluded_c_dates": days}, []


def candidate_red_codes(project_root: Path | str) -> dict[str, set[str]]:
    """买入日 -> 当天盘前凭据判红的股票。只认实盘开仓前用的那份盘前凭据；没核成不算排除，照常报漏单。"""

    from src.candidate_risk import VERSION

    result: dict[str, set[str]] = {}
    for path in sorted((Path(project_root) / "reports" / "candidate_risk").glob("[0-9]*/latest.json")):
        receipt = json.loads(path.read_text(encoding="utf-8")).get("receipt")
        if not receipt or receipt["stage"] != "PREOPEN":
            continue
        if receipt["version"] != VERSION or receipt["signal"] != path.parent.name or receipt["signal"] >= receipt["buy"]:
            raise ValueError("候选公告凭据版本或日期不符 " + path.parent.name)
        codes = {str(code) for code, reasons in receipt["red"].items() if reasons}
        if codes:
            result.setdefault(receipt["buy"], set()).update(codes)
    return result


def _candidate_red_inputs(shadow, project_root):
    """返回（去掉受阻计划的影子账，逐日判红股票，ACE 受阻日期，检查失效提醒）。

    七类红色风险：ACE 首选判红时当天 ACE 不开仓，也不改选另一腿，和实盘一致。只用于对账，不改影子账和停手判定。"""

    if project_root is None:
        return shadow, {}, set(), []
    try:
        blocked = candidate_red_codes(project_root)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        # 坏档不能当作不买的依据。另报检查失效，照常对账并保留漏单告警。
        return shadow, {}, set(), [check_failure_trigger("候选公告风险凭据", exc)]
    days: set[str] = set()
    settled: set[str] = set()
    for leg in ACE_LEG_PRIORITY:
        frame = shadow["legs"].get(leg)
        if frame is None or frame.empty:
            continue
        for day, code in zip(frame["action_date"].astype(str), frame["ts_code"].astype(str)):
            if day in blocked and day not in settled and code in blocked[day]:
                days.add(day)
        settled |= set(frame["action_date"].astype(str))
    return _without_plans_on(shadow, days), blocked, days, []


def run_alignment(
    shadow: Mapping[str, Any],
    live: pd.DataFrame,
    *,
    ma_window: int,
    lag: int,
    start: str,
    end: str,
    ace_m_start: str = "",
    raw_dir: Path | str | None = None,
    m_sort_by: str = "amount",
    ace_m_l_start: str = "",
    project_root: Path | str | None = None,
    ac_start: str = "",
) -> list[ReviewTrigger]:
    """把实盘真实买入与正式规则逐笔对照，返回对不上的每一条。

    shadow：``build_shadow_replay`` 的结果；live：实盘成交汇总里真实买入的行。
    ace_m_start：ACE+M生效的第一个行动日（配置 review_triggers.ace_m_start_date），
    留空则全程按ACE+M之前的口径；raw_dir：原始数据目录，用来重算M候选单。
    ace_m_l_start：ACE+M+L生效的第一个行动日（配置 review_triggers.ace_m_l_start_date，2026-11-26），
    留空不做L的检查。project_root 用于读取 L 历史首选、reports/c_risk 和 reports/candidate_risk 下逐日实盘凭据。
    ac_start：删除 E 后第一个行动日（配置 review_triggers.ac_start_date，见 ``alignment_window_start``），
    对账从 start 与它较晚的一天开始。实盘开盘时还拿着E、D旧仓的日子，回放里的A/C计划一并去掉
    （``_without_plans_on``），和实盘“ACE旧仓清空前不开新仓”一致。
    """

    rule_start = str(ace_m_start or "")
    transition = str(ace_m_l_start or "")
    start = alignment_window_start(start, ac_start, transition)
    aligned_shadow, stops = _alignment_inputs(shadow, ma_window=ma_window, lag=lag)
    retired_days = retired_leg_held_dates(live, aligned_shadow["action_dates"])
    ready, red_codes, red_days, red_failed = _candidate_red_inputs(_without_plans_on(aligned_shadow, retired_days), project_root)
    replay_shadow, risk_options, failed = _c_archive_inputs(ready, project_root)
    failed = red_failed + failed
    if red_codes:
        merged = {day: set(codes) for day, codes in risk_options.get("blocked_c_codes", {}).items()}
        for day, codes in red_codes.items():
            merged.setdefault(day, set()).update(codes)
        risk_options = {"blocked_c_codes": merged,
                        "excluded_c_dates": set(risk_options.get("excluded_c_dates", ())) | red_days}
    suspended = None if raw_dir is None else DailySuspensions(raw_dir)   # 停牌锁住的旧仓不占名额（2026-12-25），和实盘一致
    replay = gated_replay(
        replay_shadow, ma_window=ma_window, lag=lag, ungated_from=rule_start,
        slot_end=None if suspended is None else lambda plan, until, dates: slot_end(plan, until, dates, suspended))
    if ((risk_options.get("excluded_c_dates") or retired_days) and "position_opened" not in replay
            and replay["status"].isin(["NO_PLAN", "SKIP_OCCUPIED"]).all()):
        # 全窗口仅有的计划被排除时（C受阻，或退役腿旧仓占着），现金账不会生成 position_opened 列。
        replay = replay.assign(position_opened=False)
    return failed + alignment_triggers(
        replay,
        live,
        stop_dates=stops,
        start=str(start),
        end=str(end),
        ace_m_start=rule_start,
        m_reference=_m_reference(raw_dir, enabled=bool(rule_start), sort_by=m_sort_by),
        ace_plan_codes=plan_codes_by_date(aligned_shadow["legs"], rule_start, str(end)) if rule_start else None,
        ace_m_l_start=transition,
        l_reference=_l_reference(ace_m_l_start, project_root, raw_dir),
        suspended=suspended,
        **risk_options,
    )


def _l_reference(ace_m_l_start: str, project_root: Path | str | None, raw_dir: Path | str | None):
    if not ace_m_l_start or project_root is None:
        return None
    from src.strategy_l_reference import LReference

    return LReference(project_root, raw_dir)
