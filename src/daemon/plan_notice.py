"""开仓计划通知的展示、持仓说明和发送记录。"""
from __future__ import annotations

import csv
import json
import math
import threading
from pathlib import Path
from typing import Any

from src.candidate_risk import PENDING, RED
from src.utils.config import load_json_config, mkdir_p
from src.utils.time_utils import now_beijing
from src.open_plan_notification import ace_notice_has_plan, l_plan_details
from src.portfolio_ace_m import ACE_STATIC_LEGS, FRAMEWORK_ACE_M_L, L_LEG, position_in_family
from src.daemon.common import PROJECT_ROOT, _replace_runtime_file_with_retry, _ts_code_aliases, logger
from src.daemon.state import _position_manual_exit_only, _slot_released, load_positions
from src.daemon.plans import (
    L_SIGNAL_RECENT_PATH, _al_split_eligible, _cl_plan_preference, framework_from_config,
    has_open_local_position, loss_streak_multiplier_for, st_open_forbidden,
)
from src.daemon.buy_l import L_POV_END_TIME


def close_review_reason(plan, leg, candidate, reason):
    """只记录当前预案真正用到的票，凭据时刻、文章编号及资料提示不参与计划比较。"""
    checks = plan.get("_close_checks")
    if checks is None:
        return ""
    code = candidate["ts_code"]
    checks[leg + "|" + code] = reason
    if reason == PENDING:
        return "初选待审核。"
    if reason.startswith(RED + "，"):
        return "收盘公告核验未通过，" + reason[len(RED) + 1:] + "。本轮不纳入开仓预案，盘前复核。"
    return ""


def record_exclusion(plan, leg, candidate, reason):
    """只接受原可执行首选。收盘、看板、备选、未核验和其他原因已阻断的票不生成风险推送。"""
    from src.candidate_risk import RED, confirmed_exclusion

    affected = plan.get("_excluded")
    code = str(candidate.get("ts_code") or "")
    if (affected is None or not reason.startswith(RED + "，") or plan.get("execution_block_reason")
            or plan.get("execution_expired") or not code):
        return
    detail = confirmed_exclusion(leg, code, plan.get("signal_date"), plan.get("action_date"), reason)
    if detail:
        affected.setdefault(code, (reason, f"⛔ {leg} {_format_candidate_stock(candidate)} 本次不开仓｜{detail}"))


def _marked_positions(action_date: str, rows: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """播报用的持仓清单：停牌锁住、执行日已不占名额的旧仓标上 slot_released（只占资金、同票照旧不买）。"""
    return [dict(p, slot_released=True) if _slot_released(p, action_date) else p
            for p in (load_positions() if rows is None else rows)]


def l_plan_line(action_date: str, *, plan: dict, gate_mode: str, occasion: str) -> tuple[str, str, dict]:
    """ACE+M+L新框架的L计划摘要（推送用）；返回(文字, 首选名称, 给M摘要用的新框架参数)。现行框架返回空。"""
    try:
        config = load_json_config(PROJECT_ROOT / "config" / "config.json")
        if framework_from_config(config) != FRAMEWORK_ACE_M_L:
            return "", "", {}
        from src.rolling_signal_store import latest_signal_for_buy_date
        from src.strategy_l import L_VERSION

        signal = latest_signal_for_buy_date(L_SIGNAL_RECENT_PATH, str(action_date))
        streak = loss_streak_multiplier_for(str(action_date), config)
        reason = ""
        held_l = has_open_local_position(L_LEG, str(action_date))
        if not held_l and signal and signal.get("ts_code"):
            from src.candidate_risk import candidate_reason
            reason = candidate_reason("L", signal["ts_code"], signal.get("signal_date"), action_date,
                                      preview=occasion == "收盘")
        positions = _marked_positions(str(action_date))
        ace_codes = {str(p.get("ts_code", "")) for p in positions
                     if str(p.get("status", "")).lower() in {"open", "sell_pending"} and position_in_family(p, "ACE")}
        buy = plan["final_buy"] if ace_notice_has_plan(plan, gate_mode) else {}
        eligible = (buy.get("strategy") == "A" and _al_split_eligible(
            str(action_date), str(buy.get("ts_code", "")), signal, positions))
        now = now_beijing()
        window_closed = (str(action_date) < now.strftime("%Y%m%d")
                         or (str(action_date) == now.strftime("%Y%m%d") and now.time() >= L_POV_END_TIME))
        if (signal and not window_closed and not held_l
                and _ts_code_aliases(signal.get("ts_code")) & _ts_code_aliases(plan.get("c_blocked_code"))):
            return ("L：首选与C公告风险标的同票，不开L、不递补。", "",
                    {"framework": FRAMEWORK_ACE_M_L, "streak_mult": streak})
        cl_preference = ""
        if (not reason and buy.get("strategy") == "C" and signal and not window_closed and not plan.get("execution_expired")
                and not st_open_forbidden(buy.get("ts_code", ""), buy.get("name"))
                and not (plan.get("live_sizing") or {}).get("blocked_by_existing_position")
                and (config.get("strategy_l") or {}).get("enabled", True)
                and signal.get("l_version") == L_VERSION and signal.get("status") == "SIGNAL_READY"
                and str(signal.get("planned_buy_date")) == str(action_date)
                and signal.get("signal_date") and str(signal["signal_date"]) == str(plan.get("signal_date"))):
            try:
                cl_preference = _cl_plan_preference(
                    str(action_date), str(buy.get("ts_code", "")), signal, positions, gate_mode)
            except ValueError as exc:
                logger().warning("C、L计划分仓待核验：%s", exc)
                return ("L：C、L分仓数据待核验，暂不预估开仓金额。", "",
                        {"framework": FRAMEWORK_ACE_M_L, "cl_preference": None})
        text, first, reserve, joint = l_plan_details(
            signal, occasion=occasion, action_date=action_date, gate_mode=gate_mode,
            has_l_position=held_l, streak_mult=streak, ace_codes=ace_codes,
            l_version=L_VERSION, plan=plan, positions=positions, config=config, al_eligible=eligible,
            window_closed=window_closed, cl_preference=cl_preference)
        detail = close_review_reason(plan, "L", signal, reason) if first else ""
        if reason:
            if first:
                record_exclusion(plan, "L", signal, reason)
                text = ("L：" + _format_candidate_stock(signal) + " " + detail + "不递补。"
                        if detail else "L：首选公告还没核完，核完才开仓，不递补。" if reason == PENDING and occasion == "早盘"
                        else "L：首选未通过开仓核验，不开仓、不递补。")
            return text, "", {"framework": FRAMEWORK_ACE_M_L, "streak_mult": streak}
        return text, first, {"framework": FRAMEWORK_ACE_M_L, "l_reserve_pct": reserve, "streak_mult": streak,
                             "al_joint": joint, "cl_preference": cl_preference,
                             "l_self_allowed": (signal or {}).get("l_allowed") is True,
                             "l_signal_date": str((signal or {}).get("signal_date", ""))
                             if str((signal or {}).get("planned_buy_date")) == str(action_date) else "",
                             "l_codes": [str(signal["ts_code"])] if first else []}
    except Exception as exc:
        logger().warning("L计划摘要生成失败（不影响交易）：%s", exc)
        return "L：计划摘要没生成（不影响交易，以执行日志为准）。", "", {}


def _format_candidate_stock(candidate: dict[str, Any]) -> str:
    """把单腿第一名格式化为统一的“代码+名称”，只用于播报。"""

    code = str(candidate.get("ts_code", "") or "").strip()
    name = str(candidate.get("name", "") or "").strip()
    return " ".join(part for part in (code, name) if part) or "候选信息缺失"


def _format_strategy_candidate(strategy: str, candidate: dict[str, Any]) -> str:
    """把单腿第一名格式化为统一的“策略+代码+名称”，只用于播报。"""

    return f"{strategy}策略 {_format_candidate_stock(candidate)}"


def _ace_no_open_plan_reason(plan: dict[str, Any]) -> str:
    """无正式计划时区分持仓阻断、只读候选、零候选与产物未知。"""
    candidates = plan.get("broadcast_candidates") or {}
    reasons = plan.get("readonly_candidate_reasons") or {}
    candidate_lines = [
        _format_strategy_candidate(leg, candidates[leg])
        + (f"（{reasons[leg]}）" if reasons.get(leg) else "")
        for leg in ACE_STATIC_LEGS if leg in candidates
    ]
    if plan.get("ace_blocked_by_holdings"):
        body = "ACE不开新仓：当前ACE仍有未平仓旧仓，确认实际清仓前不新增ACE持仓。"
        if candidate_lines:
            body += "只读候选：" + "；".join(candidate_lines) + "；有候选不代表可开新仓。"
        return body
    if candidate_lines:
        return "ACE不开新仓：有候选但未形成正式开仓计划。只读候选：" + "；".join(candidate_lines) + "。"
    artifacts = plan.get("candidate_artifacts") or {}
    if all(
        artifacts.get(leg, {}).get("calculated")
        and artifacts[leg].get("candidate_count") == 0
        for leg in ACE_STATIC_LEGS
    ):
        return "ACE不开新仓：A/C当日候选产物均已计算，候选0只。"
    unknown = [leg for leg in ACE_STATIC_LEGS if not artifacts.get(leg, {}).get("calculated")]
    if unknown:
        return "ACE不开新仓：尚无正式计划；" + "/".join(unknown) + "候选产物缺失或未能读取，候选状态未知。"
    return "ACE不开新仓：尚无正式计划；已有候选产物，但候选详情或未转计划原因待核。"


_PLAN_NOTICE_LOCK = threading.Lock()


def plan_holding_line(positions: list[dict[str, Any]]) -> str:
    """汇总同一持仓的分片，按已登记的退出日和时点显示。"""
    grouped: dict[tuple[str, str, str, str], int] = {}
    for row in positions:
        code = str(row.get("ts_code") or "")
        if not code:
            continue
        day = str(row.get("planned_exit_date") or "")
        recorded = str(row.get("planned_exit_time") or "")
        if _position_manual_exit_only(row):
            exit_text = "仅人工退出"
        elif len(recorded) >= 16 and recorded[4] == "-":
            exit_text = f"计划{recorded[5:10]} {recorded[11:16]}平仓"
        else:
            label = f"{day[4:6]}-{day[6:8]}" if len(day) == 8 and day.isdigit() else day
            exit_text = f"计划{label}平仓" if label else "平仓时间待核对"
        if row.get("slot_released"):
            exit_text += "，停牌锁住、已不占名额，每天照常尝试卖出"
        key = (str(row.get("strategy_leg") or ""), code, str(row.get("name") or ""), exit_text)
        grouped[key] = grouped.get(key, 0) + int(float(row.get("shares") or 0))
    return "、".join(f"{leg} {name or code} {shares}股，{exit_text}"
                    for (leg, code, name, exit_text), shares in sorted(grouped.items()))


def closing_budget_inputs(path: Path, signal_date: str) -> dict[str, float]:
    """仅用同日已经记录的收盘账户估算 M/L，缺数据时保留待定提示。"""
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            for row in csv.DictReader(handle):
                if row.get("date") != signal_date:
                    continue
                values = {key: float(row[key]) for key in
                          ("total_asset", "available_cash", "ace_market_value", "m_market_value")}
                values["m_market_value"] += float(row.get("l_market_value") or 0.0)
                if values["total_asset"] > 0 and all(math.isfinite(v) and v >= 0 for v in values.values()):
                    return values
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, KeyError) as exc:
        logger().warning("收盘账户预算预估不可用：%s", exc)
    return {}


def read_open_plan_push(path: Path) -> dict[str, Any]:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as exc:
        logger().warning("开仓计划推送记录读取失败：%s", exc)
        return {}
    return state if isinstance(state, dict) else {}


def _close_recovery_message(action: str, signal_date: str, data_summary: str,
                            sections: dict[str, str], previous: dict[str, Any]) -> tuple[str, str, str]:
    action_label = f"{action[4:6]}-{action[6:8]}"
    signal_label = f"{signal_date[4:6]}-{signal_date[6:8]}"
    title = f"✅ {signal_label} 收盘数据已补齐并核对通过"
    heading = sections["开仓计划"].replace("明日", action_label + " ", 1)
    if heading == f"📋 {action_label} 无新开仓计划":
        heading = f"📋 {action_label} 开仓计划｜无新开仓"
    lines = [data_summary + "。收盘数据已与 Tushare 逐只核对一致。", "", heading]
    lines.extend(sections[key] for key in ("方案甲状态", "ACE", "M", "L") if sections.get(key))
    lines.append("持仓安排　" + (sections.get("持仓安排") or "无持仓"))
    old_sections = previous.get("sections")
    level = "active"
    if isinstance(old_sections, dict):
        changed = [key for key, value in sections.items() if value != old_sections.get(key, "")]
        if changed:
            title = f"📋 {action_label} 开仓计划更新"
            level = "timeSensitive"
            lines.append(f"与 {previous['sent_at']} 已推送的计划相比：")
            for key in changed:
                lines.append(f"{key}原为「{old_sections.get(key) or '无'}」，现为「{sections[key] or '无'}」。")
    return title, "\n".join(lines), level


def _save_notice_state(path, state):
    mkdir_p(path.parent)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    _replace_runtime_file_with_retry(temporary, path)


def _first_plan(title, body, checks, pending, initial_pending):
    """保留开平仓模板。初选未核完不能写成无计划或已获准下单。"""
    if PENDING in checks.values():
        heading = "明日开仓计划"
        if pending:
            heading += " " + pending["strategy"] + " " + str(pending.get("name") or pending["ts_code"])
        title = title.replace("明日无新开仓计划", heading)
        body = body.replace("ACE不开新仓：有候选但未形成正式开仓计划。只读候选：", "ACE初选：")
        body = body.replace("本轮未通过开仓核验", "初选待审核")
        body = body.replace("M：本轮没有通过核验的可执行候选。", "")
    if "待龙虎榜数据" in body:
        title = title.replace("明日无新开仓计划", "明日开仓计划待龙虎榜确认")
    return title + ("（初选待审核）" if initial_pending or checks else ""), body


def _round_labels(checks, rounds):
    if rounds.get("incomplete"):
        return "（安全审核资料待核）"
    rejected = rounds.get("c_blocked") or any(reason.startswith(RED) for reason in checks.values())
    if rejected:
        return "（部分未通过安全审核）" if "" in checks.values() else "（未通过安全审核）"
    if not checks:
        return "（无待审开仓标的）"
    return "（已通过安全审核）"


def review_quality(signal, action, checks):
    """只核对本次计划真正用到的股票。凭据允许预估不等于长附件等资料已核全。"""
    import src.candidate_risk as risk
    if not checks:
        return "complete"
    try:
        receipt = risk.decode(risk._read())
        stamp = risk._stamp()
        if (receipt["signal"], receipt["buy"]) != (signal, action) or receipt["checked"] > stamp:
            return "waiting"
        issues = receipt.get("notice_issues")
        if not isinstance(issues, list):
            return "waiting"
        incomplete = False
        c_pending = False
        for key, before in checks.items():
            leg, code = key.split("|", 1)
            if leg == "C专项":
                c_pending = True
                continue
            current = risk.check(receipt, leg, code, signal, action, stamp, preview=True)
            if current != before or (current == PENDING and code not in issues):
                return "waiting"
            if code in issues and not current.startswith(RED):
                incomplete = True
        if incomplete:
            return "partial" if receipt.get("notice_exhausted") is True else "waiting"
        return "partial" if c_pending else "complete"
    except (ValueError, TypeError, KeyError, AttributeError, OSError, OverflowError, RecursionError):
        return "waiting"  # 凭据不完整时，通知不能宣称审核通过。


def _send_close_round(path, state, review, rounds, notify, title, body):
    """锁内按执行日分别记四条回执。初选绝不占用正式计划或早盘的发送标记。"""
    action, signal, checks = review["action"], review["signal"], review["checks"]

    def wait_for(**fields):
        waiting = dict(review, waiting=True, **fields)
        if state.get("close_review") != waiting:
            state["close_review"] = waiting
            _save_notice_state(path, state)
        return ""

    if not rounds["first_sent"]:
        return wait_for(retry=True)
    if state.get("initial_plan") != action:
        first, text = _first_plan(title, body, checks, rounds["pending"], rounds["initial_pending"])
        if not notify("buy_result", first, text, level="timeSensitive"):
            return wait_for(retry=True)
        state["initial_plan"] = action
        state["initial_l_held"] = rounds["l_held"]
        state["initial_l_codes"] = [key[2:] for key in checks if key.startswith("L|")]
        state["close_review"] = dict(review, retry=True)
        _save_notice_state(path, state)
        logger().info("[开仓计划推送] 已推送初选 %s %s", signal, action)
    if not rounds["ready"]:
        return wait_for(wait_data=True)
    if not checks and not rounds.get("c_blocked") and (state.get("close_plan") or {}).get("action_date") != action:
        # 没有待开仓标的，初选和原持仓退出安排已经发过，不发第二轮“免审”。
        if state.get("close_review") != review:
            state["close_review"] = review
            _save_notice_state(path, state)
        return None
    quality = review_quality(signal, action, checks)
    if quality == "waiting":
        return wait_for(quality=quality)
    review["quality"] = quality
    rounds["incomplete"] = quality == "partial"
    if not rounds["summary"]:
        return wait_for(retry=True)
    label = _round_labels(checks, rounds)
    if state.get("reviewed_summary") != [action, label]:
        if not notify("daily_summary", f"📋 收盘候选统计 {signal}" + label, rounds["summary"]):
            return wait_for(retry=True)
        state["reviewed_summary"] = [action, label]
        state["close_review"] = dict(review, retry=True)
        _save_notice_state(path, state)
    return label


def deliver_open_plan_notice(path: Path, action: str, occasion: str, title: str, body: str,
                             sections: dict[str, str], notify, *, force: bool = False,
                             recovery: tuple[str, str, str] | None = None, exclusions_only: bool = False,
                             signal_date: str = "", checks=None, expected_review=None, rounds=None) -> bool:
    """只在推送渠道接受后落标，兼容仅有 last_pushed 的旧记录。"""
    key = f"{action}-{occasion}"
    with _PLAN_NOTICE_LOCK:
        state = read_open_plan_push(path)
        event, level = "buy_result", "timeSensitive"
        previous = state.get("close_plan")
        if not isinstance(previous, dict) or previous.get("action_date") != action or not previous.get("sent_at"):
            previous = {}
        if occasion == "收盘":
            prior = state.get("close_review")
            if expected_review == {} and (not previous or state.get("last_pushed") != key):
                return True  # 旧版补发必须仍有同日已发记录，不能在记录已撤回时补发。
            if expected_review is not None and (prior or {}) != expected_review:
                return True  # 等待期间已有较新的计划，不能让旧回调覆盖它。
            if state.get("last_pushed") == f"{action}-早盘":
                return True
            review = dict(signal=signal_date, action=action, checks=checks or {})
            if rounds:
                suffix = _send_close_round(path, state, review, rounds, notify, title, body)
                if suffix is None:
                    return True
                if not suffix:
                    return False
                title += suffix
                if rounds["incomplete"] and PENDING in review["checks"].values():
                    body = body.replace("初选待审核", "安全审核未完成，本轮不纳入开仓计划")
                sections = dict(sections, 审核状态=suffix)
            elif PENDING in review["checks"].values():
                waiting = dict(review, waiting=True)
                if prior != waiting:
                    state["close_review"] = waiting
                    _save_notice_state(path, state)
                    logger().info("[开仓计划推送] %s 等首轮有效公告核验，不提前发送空计划", action)
                return False
            state["close_review"] = review
            if previous.get("sections") == sections:
                # 只更新内部核验进度。核对批次、核对时间本身不构成一次计划变更。
                if recovery:
                    state["recovered_plan"] = [action, recovery[1]]
                if prior != review or recovery:
                    _save_notice_state(path, state)
                return True
            if recovery is not None and not rounds:
                signal_date, generation, summary = recovery
                title, body, level = _close_recovery_message(action, signal_date, summary, sections, previous)
                event = "system_error"
            elif previous and isinstance(previous.get("sections"), dict):
                if ("无新开仓计划" in previous["sections"].get("开仓计划", "")
                        and sections.get("开仓计划", "").startswith("📋 明日开仓计划")):
                    body = f"更正 {previous['sent_at']} 的“无新开仓计划”，以本条为准。\n" + body
                if title.startswith("📋 明日开仓计划"):
                    title = title.replace("明日开仓计划", "明日开仓计划更新", 1)
                elif title.startswith("📋 "):
                    title = "📋 明日开仓计划更新｜" + title[2:]
            elif state.get("last_pushed") == key and not force:
                return True  # 旧版只留下发送标记，不能凭空断言计划已变化。
        elif state.get("last_pushed") == key and not (force or exclusions_only):
            return True
        # 不把证据附件、资料缺口、复核时刻、持仓估值作为风险去重键。
        sent = state.get("excluded", {}) if state.get("excluded_day") == action else {}
        fresh = {}
        for key_code, line in sections.items():
            if not key_code.startswith("排除正文/"):
                continue
            code = key_code.split("/", 1)[1]
            reason = sections["排除原因/" + code]
            if sent.get(code) == reason:
                body = "\n".join(item for item in body.splitlines() if item != line)
            else:
                fresh[code] = reason
        if exclusions_only and not fresh:
            return True
        if not notify(event, title, body, level=level):
            if rounds:
                state["close_review"] = dict(review, retry=True)
                _save_notice_state(path, state)
            logger().error("[开仓计划推送] %s通知未获渠道确认，保留重试资格：%s", occasion, title)
            return False
        if fresh:
            state.update(excluded_day=action, excluded={**sent, **fresh})
        state["last_pushed"] = key
        if occasion == "收盘":
            state["close_plan"] = {"action_date": action, "sent_at": now_beijing().strftime("%H:%M"),
                                   "sections": sections}
        if recovery is not None:
            state["recovered_plan"] = [action, recovery[1]]
        _save_notice_state(path, state)
        logger().info("[开仓计划推送] 已推送 %s:%s", occasion, title)
        return True
