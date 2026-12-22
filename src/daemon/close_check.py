"""收盘数据核对与自动重算（2026-12-10 起，用户要求：既不能漏选，也不能算错；自己发现、自己改正，不靠人每天重跑）。

每2分钟看一次（后台线程，只在配置 close_data_check.enabled 打开时做事）：
1. 收盘采集因为行情快照过时拒绝补当天日线时（data/state/close_snapshot_stale.json），推一次说明，流水线自己等QMT日线到齐重跑。
   之后要有结果（2026-12-10用户要求：不能只说“不用处理”，兜底成没成功、最终怎样都要说）：数据和本批收盘计划核对通过后推最终结果（附数据来源及正式开仓结论）；到17:30还没走完推一次“仍在等”，写明卡在哪
   （QMT日线、Tushare核对数据各到了没有）和接下来怎么办；23:00仍没走完照旧由收盘流水线推“到23:00仍未完成”。
2. 收盘流水线跑完、QMT宿主收到Tushare参考数据（data/reference/close_reference.json）后，用 src/close_data_check.py 逐日逐只比：
   - 一致 → 记“已核对一致”；行情快照落后的批次另发补齐结果和计划；
   - 不一致 → 推送“正在自动重算”，后台重跑这一天的收盘流水线（QMT采集会重新生成不一致的日子、仍不一致就整天改用Tushare
     数据），跑完再比；一致了推送改正前后的计划并重推开仓计划，最多重算 max_repairs 次；
   - 重算后仍不一致、或到执行日 repair_cutoff 还没核对通过 → 推送“ACE、M不开新仓”（L不受影响）。
核对结果写在 data/state/close_data_check.json，开仓门禁（组合状态机、M、计划推送）读同一份。
"""
from __future__ import annotations

import datetime
import hashlib
import json
import time
from pathlib import Path
from typing import Any

from src.close_data_check import (
    REPAIR_NOTE_PATH,
    VERIFIED,
    check_against_reference,
    load_reference,
    load_stale_snapshot_note,
    read_status,
    reference_digest,
    settings_from_config,
    verified_plan_generation,
    write_status,
)
from src.utils.config import load_json_config
from src.utils.time_utils import now_beijing
from src.daemon import pipeline, reports
from src.daemon.common import PROJECT_ROOT, _notify, _notify_once_per, logger, next_n_trade_days
from src.daemon.plans import _expected_signal_date

TICK_SECONDS = 120
REPAIR_LEAD_MINUTES = 30          # 截止时间前30分钟起不再发起新的重算（重算一趟约10~15分钟）
TERMINAL = ("failed", "unavailable")
STALE_WAIT_REMINDER = datetime.time(17, 30)   # 行情落后的日子到这时流水线还没走完，推一次进展（正常日子约15:20走完）
_STALE_PUSHED: set[str] = set()
_STALE_FOLLOWUP_PUSHED: set[str] = set()      # "done:日期:批次" / "waiting:日期"


def _mmdd(day: str) -> str:
    return "%s-%s" % (day[4:6], day[6:8]) if len(day) == 8 else day


def _cutoff_at(settings: dict[str, Any], action_date: str) -> datetime.datetime:
    hour, minute = (int(x) for x in str(settings["repair_cutoff"]).split(":")[:2])
    day = datetime.datetime.strptime(action_date, "%Y%m%d")
    return day.replace(hour=hour, minute=minute, tzinfo=now_beijing().tzinfo)


def _pipeline_running() -> bool:
    thread = pipeline._pipeline_thread
    return thread is not None and thread.is_alive()


def _data_signature(reference: dict[str, Any]) -> str:
    """参考数据生成时间 + 参与比对的QMT文件内容：都没变就不必重比（QMT里少读几千行）。"""
    # C 凭据另行按代码和日期核验，行情本身未变时不重复核对和修复。
    market = {k: v for k, v in reference.items() if k != "c_risk"}
    digest = hashlib.sha1(reference_digest(market).encode("ascii"))
    digest.update(str(reference.get("generated_at", "")).encode("utf-8"))
    raw = PROJECT_ROOT / "data" / "raw"
    paths = [raw / "limit_list" / ("%s.csv" % d) for d in sorted(reference.get("limit_lists") or {})]
    paths += [raw / "daily" / ("%s.csv" % d) for d in sorted(reference.get("daily") or {})]
    for path in paths:
        digest.update(path.name.encode("ascii"))
        try:
            digest.update(path.read_bytes())
        except OSError:
            digest.update(b"<missing>")
    return digest.hexdigest()


def _plan_brief(action_date: str) -> str:
    """推送里对比用的一句话：ACE开哪只、M首选哪只。"""
    parts = []
    plan = reports._last_final_plan
    if plan and str(plan.get("action_date", "")) == action_date:
        fb = plan.get("final_buy")
        parts.append("%s %s(%s)" % (fb.get("strategy", "?"), fb.get("name", ""), fb.get("ts_code", ""))
                     if fb else "ACE无开仓计划")
    else:
        parts.append("ACE计划未知")
    try:
        from src.rolling_signal_store import latest_signal_for_buy_date
        from src.daemon.buy_m import M_SIGNAL_RECENT_PATH

        signal = latest_signal_for_buy_date(M_SIGNAL_RECENT_PATH, action_date)
        first = ((signal or {}).get("candidates") or [None])[0]
        parts.append("M首选 %s(%s)" % (first.get("name", ""), first.get("ts_code", "")) if first else "M无候选")
    except Exception as exc:  # noqa: BLE001
        logger().warning("收盘数据核对：读M候选失败（只影响推送文字）：%s", exc)
    return "，".join(parts)


def _repair_note_text(signal_date: str) -> str:
    try:
        note = json.loads((PROJECT_ROOT / REPAIR_NOTE_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "已重跑收盘流水线"
    if str(note.get("signal_date")) != signal_date:
        return "已重跑收盘流水线"
    bits = []
    if note.get("rebuilt_days"):
        bits.append("重新生成了%s的涨停池" % "、".join(_mmdd(d) for d in note["rebuilt_days"]))
    if note.get("reference_days"):
        bits.append("%s改用Tushare涨停池" % "、".join(_mmdd(d) for d in note["reference_days"]))
    for day, count in sorted((note.get("daily_patched") or {}).items()):
        bits.append("%s日线有%d只改用Tushare的值" % (_mmdd(day), int(count)))
    return "；".join(bits) or "已重跑收盘流水线"


def _push_stale_note(now: datetime.datetime, settings: dict[str, Any]) -> None:
    day = now.strftime("%Y%m%d")
    note = load_stale_snapshot_note(PROJECT_ROOT, day)
    if note is None or day in _STALE_PUSHED:
        return
    if _stale_pipeline_generation(day, settings):
        return
    head = "收盘采集时有%s只股票的行情快照停在%s以前（最早%s，最晚%s），行情线路可能落后。系统没有用过时快照，" % (
        note.get("first_count", note.get("count")), note.get("min_clock"), note.get("earliest"), note.get("latest"))
    title = "⚠️ %s行情快照落后，改从QMT服务器下载当天日线" % _mmdd(day)
    if note.get("resolved"):
        body = head + ("已从QMT服务器取到当天日线，收盘流水线照常走；晚上还会和Tushare逐只核对，核对通过才开仓。"
                       "走完会再推送结果。不用处理。")
    else:
        body = head + ("15:35起从QMT服务器逐只下载当天日线（正常约10分钟，线路慢时更久），下完收盘流水线自动接着走、"
                       "出明日计划；晚上还会和Tushare逐只核对，核对通过才开仓。走完会再推送结果，到17:30还没走完也会推送进展。"
                       "不用处理。")
    sent = _notify_once_per("close_snapshot_stale:%s" % day, 24 * 3600, title, body, level="active")
    if sent:
        _STALE_PUSHED.add(day)


def _daily_source_text(day: str, stale: dict[str, Any]) -> str:
    """当天日线最后是怎么补齐的：收盘采集留下的快照落后记录（从QMT服务器下载了多少只）和重算记录（Tushare改了多少只）。"""
    try:
        note = json.loads((PROJECT_ROOT / REPAIR_NOTE_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        note = {}
    patched = int((note.get("daily_patched") or {}).get(day, 0) or 0) if str(note.get("signal_date")) == day else 0
    downloaded = int(stale.get("downloaded", 0) or 0)
    bits = []
    if downloaded:
        bits.append("当天日线有%d只是收盘后从QMT服务器下载的" % downloaded)
    if patched:
        bits.append("当天日线有%d只用了Tushare的值" % patched)
    return "，".join(bits) or "当天日线来自QMT"


def _stale_pipeline_generation(day: str, settings: dict[str, Any]) -> str | None:
    signal = datetime.datetime.strptime(day, "%Y%m%d").date()
    if _pipeline_running() or not pipeline.post_market_marker_path(signal).exists():
        return None
    action_date = next_n_trade_days(signal, 1).strftime("%Y%m%d")
    return verified_plan_generation(PROJECT_ROOT, day, action_date, settings)


def _before_open_notice(now: datetime.datetime, action_date: str) -> bool:
    """执行日的08:50起由既有早盘推送接手。"""
    today = now.strftime("%Y%m%d")
    return today < action_date or (today == action_date and now.time() < datetime.time(8, 50))


def _push_stale_followup(now: datetime.datetime, settings: dict[str, Any], signal: datetime.date, result: str) -> None:
    """到17:30提示进展，本批数据与计划核对通过后再发最终通知。"""
    day = signal.strftime("%Y%m%d")
    note = load_stale_snapshot_note(PROJECT_ROOT, day)
    if note is None:
        return
    action_date = next_n_trade_days(signal, 1).strftime("%Y%m%d")
    if result in VERIFIED:
        entry = read_status(PROJECT_ROOT).get(day) or {}
        generation = entry.get("plan_generation")
        key = f"done:{day}:{generation}"
        if (generation and key not in _STALE_FOLLOWUP_PUSHED and _before_open_notice(now, action_date)
                and not _pipeline_running() and pipeline.post_market_marker_path(signal).exists()):
            if reports.push_recovered_close_plan(day, action_date, generation, _daily_source_text(day, note)):
                _STALE_FOLLOWUP_PUSHED.add(key)
                _STALE_PUSHED.add(day)
        return
    if result in TERMINAL or day != now.strftime("%Y%m%d"):
        return
    if now.time() < STALE_WAIT_REMINDER or "waiting:" + day in _STALE_FOLLOWUP_PUSHED:
        return
    if _stale_pipeline_generation(day, settings):
        ref = load_reference(PROJECT_ROOT)
        verifying = ("Tushare核对数据已收到，正在逐只核对" if ref and str(ref.get("signal_date")) == day
                     else "正在等待Tushare核对数据")
        title = f"⏳ {_mmdd(day)} 收盘日线已补齐，待核对"
        body = f"{_daily_source_text(day, note)}。{verifying}。核对通过后显示{_mmdd(action_date)}的最终开仓计划。"
        if _notify_once_per("close_snapshot_stale_waiting:%s" % day, 24 * 3600, title, body, level="active"):
            _STALE_FOLLOWUP_PUSHED.add("waiting:" + day)
        return
    reference = load_reference(PROJECT_ROOT)
    has_reference = bool(reference and str(reference.get("signal_date")) == day)
    title = "⚠️ %s收盘流水线仍在等数据，明日计划还没生成" % _mmdd(day)
    server = "QMT当天日线还差%s只没取到（正从QMT服务器逐只下载）" % note.get("count", "?")
    body = ("到%s还没走完：行情快照停在%s，%s；Tushare核对数据%s。%s"
            "到23:00仍没走完会再推送；到明天%s还没核对通过，明天ACE、M不开新仓，L照常。" % (
                now.strftime("%H:%M"), note.get("latest", "?"), server,
                "已收到" if has_reference else "还没发布（Tushare当天的涨停池或日线还没出全）",
                "系统正在用Tushare数据补当天日线，流水线每5分钟重跑。" if has_reference
                else "Tushare发布后系统会自动用它补当天日线，不用处理。",
                settings["repair_cutoff"]))
    if _notify_once_per("close_snapshot_stale_waiting:%s" % day, 24 * 3600, title, body, level="active"):
        _STALE_FOLLOWUP_PUSHED.add("waiting:" + day)


def _repush_plan(action_date: str, now: datetime.datetime) -> None:
    """改正后重推计划：先按改正后的数据和核对结果重算一遍（和08:50早盘推送同一做法），
    免得推出去的是核对没通过时算的旧计划。执行日08:50以前改正的，08:50早盘推送照常重算并推送，带上核对结果。"""
    today = now.strftime("%Y%m%d")
    if today >= action_date and now.time() < datetime.time(8, 50):
        return
    reports.report_next_day_candidates()
    reports.push_open_plan_notification("收盘" if today < action_date else "早盘", force=True)


def _write(signal_date: str, entry: dict[str, Any], now: datetime.datetime) -> None:
    entry["updated_at"] = now.strftime("%Y-%m-%d %H:%M:%S")
    write_status(PROJECT_ROOT, signal_date, entry)


def _fail(signal_date: str, action_date: str, entry: dict[str, Any], status: str, now: datetime.datetime) -> str:
    entry["status"] = status
    _write(signal_date, entry, now)
    if status == "unavailable":
        title = "⛔ %s没取到Tushare核对数据：ACE、M不开新仓" % _mmdd(action_date)
        body = ("到%s %s还没收到%s收盘后的Tushare核对数据（虚拟机转发程序或Tushare出了问题），没法确认QMT采的涨停池和日线"
                "没漏、没算错。按规则%s ACE、M不开新仓，L照常。" % (
                    _mmdd(action_date), entry.get("cutoff", ""), _mmdd(signal_date), _mmdd(action_date)))
    elif entry.get("plan_pending"):
        title = "⛔ %s收盘计划未就绪：ACE、M不开新仓" % _mmdd(action_date)
        body = ("%s收盘原始数据已和Tushare一致，但未取得对应批次的开仓计划和停手判定。"
                "按规则%s ACE、M不开新仓，L照常。" % (_mmdd(signal_date), _mmdd(action_date)))
    else:
        title = "⛔ %s收盘数据核对未通过：ACE、M不开新仓" % _mmdd(action_date)
        body = ("%s收盘后QMT采的数据和Tushare不一致，自动重算%d次后仍不一致：%s。按规则%s ACE、M不开新仓，L照常。" % (
            _mmdd(signal_date), int(entry.get("attempts", 0)), entry.get("summary", ""), _mmdd(action_date)))
    logger().error("收盘数据核对：%s；%s", title, body)
    _notify_once_per("close_data_check_fail:%s:%s" % (signal_date, status), 12 * 3600, title, body,
                     level="timeSensitive")
    return status


def _c_review_notice(config, day, now):
    """候选凭据晚于收盘计划送达时，用同一正式决策链更新一次；失败下轮重试。"""
    from src.c_risk import REQUEST, c_risk_detail
    path = PROJECT_ROOT / REQUEST
    if not config.get("c_risk_enabled") or not path.is_file():
        return
    req = json.loads(path.read_text(encoding="utf-8"))
    if not req or req.get("signal_date") != day:
        return
    action = req["planned_buy_date"]
    if now.strftime("%Y%m%d%H%M") >= action + "0850":
        return
    entry = dict(read_status(PROJECT_ROOT).get(day) or {})
    if entry.get("action_date") != action:
        return
    level, reason = c_risk_detail(dict(strategy_leg="C", ts_code=req["code"], signal_date=day),
                                  action, config, PROJECT_ROOT, preview=True)
    # 夜间风险升级即使候选未变也要更正。盘前结论由 08:50 例行计划统一播报。
    previous = entry.get("c_notice") == req
    if previous and entry.get("c_level") == level and entry.get("c_reason") == reason:
        return
    if now.strftime("%Y%m%d") == action or level == "UNKNOWN":
        if previous and level != entry.get("c_level"):
            entry.update(c_level=level, c_reason=reason)
            _write(day, entry, now)
        return
    plan = reports._log_decision_chain_summary(day)
    if not plan or plan.get("action_date") != action:
        return
    checks = {}
    title, body, sections = reports._render_open_plan_notice(dict(plan, _close_checks=checks), "收盘")
    if not reports.deliver_open_plan_notice(reports._PLAN_PUSH_STATE, action, "收盘",
                                            title, body, sections, _notify, force=True,
                                            signal_date=day, checks=checks):
        return
    entry["c_notice"] = req
    entry["c_level"] = level
    entry["c_reason"] = reason
    _write(day, entry, now)


def _retry_close_notice(now):
    try:
        if not _pipeline_running():
            reports.retry_close_plan_notice(now)
    except Exception as exc:
        logger().warning("收盘预案公告核验通知失败，下轮重试，不影响交易：%s", exc)


def close_data_check_tick(now: datetime.datetime | None = None) -> str:
    """做一轮核对；返回这一轮的结论（测试用）。"""
    now = now or now_beijing()
    config = load_json_config(PROJECT_ROOT / "config" / "config.json")
    settings = settings_from_config(config)
    if not settings["enabled"]:
        _retry_close_notice(now)
        return "disabled"
    _push_stale_note(now, settings)
    signal = _expected_signal_date()
    result = _check_close_data(now, settings, signal)
    _push_stale_followup(now, settings, signal, result)
    if result == "pending" or result in VERIFIED:
        _retry_close_notice(now)
    if result in VERIFIED:
        try:
            _c_review_notice(config, signal.strftime("%Y%m%d"), now)
        except Exception as exc:
            logger().warning("C候选核验结果播报异常，下轮重试：%s", exc)
    return result


def _check_close_data(now: datetime.datetime, settings: dict[str, Any], signal: datetime.date) -> str:
    if _pipeline_running():
        return "pipeline_running"
    signal_date = signal.strftime("%Y%m%d")
    action_date = next_n_trade_days(signal, 1).strftime("%Y%m%d")
    entry = dict(read_status(PROJECT_ROOT).get(signal_date) or {})
    entry.update({"signal_date": signal_date, "action_date": action_date, "cutoff": str(settings["repair_cutoff"])})
    entry.setdefault("attempts", 0)
    status = str(entry.get("status") or "")
    cutoff = _cutoff_at(settings, action_date)
    past_cutoff = now >= cutoff
    if status in TERMINAL and past_cutoff:
        return status                                   # 截止后不再翻案，和已推送的“不开新仓”一致
    generation = verified_plan_generation(PROJECT_ROOT, signal_date, action_date, settings)
    reference = load_reference(PROJECT_ROOT)
    if not reference or str(reference.get("signal_date")) != signal_date:
        if status in VERIFIED and generation and entry.get("plan_generation") == generation:
            return status
        # QMT启动时会补建没有持久化的raw和计划。既有批准保持可恢复，
        # 但交易门禁在原始输入和计划有效且重新对应前始终不放行。
        if past_cutoff and status in VERIFIED:
            return "plan_pending"
        if past_cutoff:
            return _fail(signal_date, action_date, entry, "unavailable", now)
        if status != "pending":
            entry["status"] = "pending"
            _write(signal_date, entry, now)
        return "pending"
    if past_cutoff and status in VERIFIED and not generation:
        return "plan_pending"            # 计划或原始文件尚未恢复，等启动补采，交易门禁仍闭合
    generated = str(reference.get("generated_at", ""))
    signature = _data_signature(reference)
    if entry.get("checked_sig") == signature:
        if status in VERIFIED and generation and entry.get("plan_generation") == generation:
            return status
        if status in TERMINAL and not generation:
            return status
    if entry.get("reference_generated_at") not in (None, generated):
        entry["attempts"] = 0                            # Tushare数据更新过：按新数据重新核对、重新给重算机会
    result = check_against_reference(PROJECT_ROOT, reference, settings)
    entry["reference_generated_at"] = generated
    if result["ok"] and generation:
        only_plan = entry.pop("plan_pending", False)
        corrected = status in ("repairing",) + TERMINAL or int(entry.get("attempts", 0)) > 0
        entry.update({"status": "corrected" if corrected else "confirmed", "checked_sig": signature,
                      "plan_generation": generation})
        if corrected:
            entry["plan_after"] = _plan_brief(action_date)
            entry["repair_note"] = _repair_note_text(signal_date)
        _write(signal_date, entry, now)
        use_recovery_notice = (corrected and _before_open_notice(now, action_date)
                               and bool(load_stale_snapshot_note(PROJECT_ROOT, signal_date))
                               and pipeline.post_market_marker_path(signal).exists())
        if corrected and status != "corrected" and not use_recovery_notice:
            title = ("✅ %s收盘计划已重算" if only_plan
                     else "✅ %s收盘数据已改正，计划已重算") % _mmdd(signal_date)
            body = "%s。%s，数据与Tushare逐只核对一致。计划：%s → %s。" % (
                entry.get("summary", ""), entry["repair_note"], entry.get("plan_before", "未知"), entry["plan_after"])
            logger().warning("收盘数据核对：%s；%s", title, body)
            _notify("system_error", title, body, level="timeSensitive")
            _repush_plan(action_date, now)
        else:
            logger().info("收盘数据核对：%s 收盘数据已与Tushare逐只核对一致（%s生成的参考数据）", signal_date, generated)
        return entry["status"]
    entry["plan_pending"] = bool(result["ok"] and not generation)
    entry.pop("plan_generation", None)
    entry["summary"] = ("原始数据核对一致，缺本批次有效开仓计划和停手判定"
                        if entry["plan_pending"] else result["summary"])
    entry["checked_sig"] = signature
    if past_cutoff:
        return _fail(signal_date, action_date, entry, "failed", now)
    no_time = now >= cutoff - datetime.timedelta(minutes=REPAIR_LEAD_MINUTES)
    if int(entry["attempts"]) >= int(settings["max_repairs"]) or no_time:
        return _fail(signal_date, action_date, entry, "failed", now)
    first = int(entry["attempts"]) == 0
    if first:
        entry["plan_before"] = _plan_brief(action_date)
    entry["attempts"] = int(entry["attempts"]) + 1
    entry["status"] = "repairing"
    _write(signal_date, entry, now)
    started = pipeline._start_post_market_pipeline(
        signal_date, reason="收盘数据或计划未通过核验，自动重算（第%d次）" % entry["attempts"],
        retry_until=cutoff - datetime.timedelta(minutes=REPAIR_LEAD_MINUTES))
    if not started:
        entry["attempts"] = int(entry["attempts"]) - 1
        _write(signal_date, entry, now)
        return "repair_deferred"
    logger().warning("收盘数据核对：%s 未通过（%s），已启动第%d次自动重算", signal_date, entry["summary"],
                     entry["attempts"])
    if first:
        title = ("⚠️ %s收盘计划未就绪，正在自动重算" if entry["plan_pending"]
                 else "⚠️ %s收盘数据和Tushare不一致，正在自动重算")
        _notify("system_error", title % _mmdd(signal_date),
                "%s。系统已自动重跑收盘流水线，重算完再推送改正后的计划；"
                "核对通过前ACE、M不开新仓。原计划：%s。不用处理。" % (entry["summary"], entry["plan_before"]),
                level="timeSensitive")
    return "repairing"


def close_data_check_loop() -> None:
    """后台线程：每2分钟核对一次；任何异常只记日志，不影响交易。"""
    while True:
        try:
            close_data_check_tick()
        except Exception as exc:  # noqa: BLE001
            logger().warning("收盘数据核对异常（下一轮再试）：%s", exc)
        time.sleep(TICK_SECONDS)


__all__ = ["close_data_check_loop", "close_data_check_tick"]
