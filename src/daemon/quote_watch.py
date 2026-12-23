"""盘中只读检查。在原有轮询里批量取参考股、计划和持仓，不产生交易动作。"""
from __future__ import annotations

import csv
import datetime
import json
import re
import time
from typing import Any

from src.quote_freshness import BUY_STALE_QUOTE_SECONDS, quote_timestamp
from src.rolling_signal_store import latest_signal_for_buy_date
from src.utils.config import load_json_config
from src.utils.time_utils import BEIJING_TZ, now_beijing
from src.daemon.common import PROJECT_ROOT, _notify, is_trade_day, logger
from src.daemon.qmt import _QuoteRecheck, _qmt_get, _qmt_lock
from src.daemon.state import load_positions
from src.daemon.plans import L_SIGNAL_RECENT_PATH
from src.daemon.buy_m import M_SIGNAL_RECENT_PATH

REFERENCE_GROUPS = {
    "沪主板": ("600036.SH", "601318.SH"), "深主板": ("000001.SZ", "000333.SZ"),
    "创业板": ("300750.SZ", "300059.SZ"), "科创板": ("688981.SH", "688008.SH"),
    "北交所": ("920799.BJ", "920982.BJ"),
}
QUOTE_WATCH_CODES = tuple(c for group in REFERENCE_GROUPS.values() for c in group)
QUOTE_WATCH_SECONDS = 60
QUOTE_LAG_ALERT_SECONDS = 120
CONFIRM_TICKS = 2
WINDOWS = ((datetime.time(9, 31), datetime.time(11, 29)), (datetime.time(13, 1), datetime.time(14, 57)))
_state: dict[str, Any] = {"day": ""}


def _in_window(now: datetime.datetime) -> bool:
    return is_trade_day(now.date()) and any(a <= now.time() < b for a, b in WINDOWS)


def _age(quote, now):
    stamp = quote_timestamp(quote)
    if stamp and stamp.date() == now.date() and stamp <= now:
        return (now - stamp).total_seconds()
    return None


def freshest_quote_age(quote_map: Any, now: datetime.datetime) -> float | None:
    """仅用于描述整组落后程度，不能用来判断局部恢复。"""
    current = now.replace(tzinfo=BEIJING_TZ) if now.tzinfo is None else now.astimezone(BEIJING_TZ)
    ages = (_age((quote_map or {}).get(code), current) for code in QUOTE_WATCH_CODES)
    return min((a for a in ages if a is not None), default=None)


def _targets(now):
    """只读已保存的计划和持仓，不触发计划重算、账户查询或持仓清理。"""
    day = now.strftime("%Y%m%d")
    codes = set()
    errors = []
    try:
        for p in load_positions():
            if str(p.get("status", "")).lower() in ("open", "sell_pending"):
                codes.add(str(p["ts_code"]))
    except Exception as exc:
        errors.append("持仓")
        logger().warning("行情检查读取持仓失败：%s", exc)
    if now.time() <= datetime.time(10, 30):
        orders = PROJECT_ROOT / "reports" / "live_trade" / "combined" / ("combined_planned_orders_%s.csv" % day)
        try:
            if orders.is_file():
                with orders.open(encoding="utf-8-sig") as handle:
                    codes.update(str(row["ts_code"]) for row in csv.DictReader(handle) if row.get("ts_code"))
        except Exception as exc:
            errors.append("组合计划")
            logger().warning("行情检查读取计划失败：%s", exc)
        for path in (M_SIGNAL_RECENT_PATH, L_SIGNAL_RECENT_PATH):
            try:
                sig = latest_signal_for_buy_date(path, day)
                if sig is None and path.is_file():
                    data = json.loads(path.read_text(encoding="utf-8-sig"))
                    rows = data.get("signals") if isinstance(data, dict) else data
                    if not isinstance(rows, list) or any(not isinstance(x, dict) for x in rows):
                        raise ValueError("信号文件结构异常")
                if sig and sig.get("status") == "SIGNAL_READY":
                    for item in [sig] + list(sig.get("candidates") or []):
                        if isinstance(item, dict) and item.get("ts_code"):
                            codes.add(str(item["ts_code"]))
            except Exception as exc:
                errors.append(path.stem)
                logger().warning("行情检查读取信号失败：%s", exc)
    valid = {c for c in codes if re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", c)}
    if codes - valid:
        errors.append("标的代码")
    return valid, errors


def _fetch_quotes(codes) -> Any:
    config = load_json_config(PROJECT_ROOT / "config" / "config.json")
    if not (config.get("broker_adapter_enabled") and config.get("qmt_enabled")):
        return None
    try:
        with _qmt_lock:
            return _qmt_get(config.get("broker", {})).get_full_tick(list(codes)) or {}
    except Exception as exc:
        logger().warning("盘中行情检查无法读取QMT报价：%s", exc)
        return {}


def _watch_status(now, quotes, targets, errors):
    """时间不可核、停牌和低频成交不等同于整条线路断开。"""
    labels = {code: group for group, codes in REFERENCE_GROUPS.items() for code in codes}
    labels.update({c: "持仓或计划" for c in targets})
    bad = {name: "范围无法核验" for name in errors}
    waiting = set()
    ages = []
    for code, label in labels.items():
        quote = quotes.get(code)
        age = _age(quote, now)
        if getattr(quote, "suspended", False):
            bad[code] = label + "停牌"
        elif age is None:
            stamp = quote_timestamp(quote)
            if quote is None:
                bad[code] = label + "无报价"
            elif stamp is None:
                bad[code] = label + "时间戳缺失或无效"
            elif stamp.date() != now.date():
                bad[code] = label + "非当日行情"
            else:
                bad[code] = "%s时间超前%.3f秒" % (label, (stamp - now).total_seconds())
        else:
            ages.append(age)
            if age > QUOTE_LAG_ALERT_SECONDS:
                bad[code] = "%s落后%.0f秒" % (label, age)
            elif age > BUY_STALE_QUOTE_SECONDS:
                waiting.add(code)
    return bad, waiting, ages


def _watch_reason(detail):
    for reason in ("时间超前", "时间戳缺失或无效", "非当日行情", "无报价", "落后", "停牌"):
        if reason in detail:
            return reason
    return "范围无法核验"


def quote_watch_tick(now: datetime.datetime | None = None, quote_map: Any = None, *, targets=None) -> str:
    realtime = now is None and quote_map is None
    now = now or now_beijing()
    now = now.replace(tzinfo=BEIJING_TZ) if now.tzinfo is None else now.astimezone(BEIJING_TZ)
    day = now.strftime("%Y%m%d")
    if _state["day"] != day:
        _state.update(day=day, previous=set(), reported=set(), good=0, alerted=False, worst=0.0, scope=set())
    if not _in_window(now):
        _state.update(previous=set(), good=0)
        return "idle"
    errors = []
    if quote_map is None:
        targets, errors = _targets(now)
        quote_map = _fetch_quotes(QUOTE_WATCH_CODES + tuple(sorted(targets - set(QUOTE_WATCH_CODES))))
        if quote_map is None:
            _state.update(previous=set(), good=0)
            return "disabled"
    if realtime:
        now = now_beijing()
        if now.strftime("%Y%m%d") != day or not _in_window(now):
            _state.update(previous=set(), good=0)
            return "idle"
        # 一次合批、仅复查超前的标的。新响应缺票也不能沿用第一批报价，不把重查当成第二轮。
        end = next(b for a, b in WINDOWS if a <= now.time() < b)
        check = _QuoteRecheck(quote_map, now, end)
        if check.codes:
            refreshed = (_fetch_quotes(check.codes) or {}) if check.wait() else {}
            now = now_beijing()
            if now.strftime("%Y%m%d") != day or now.time() >= end or not _in_window(now):
                _state.update(previous=set(), good=0)
                return "idle"
            quote_map = dict(quote_map)
            for code in check.codes:
                quote_map[code] = refreshed.get(code)
            logger().info("盘中行情超前复查：%s，最大超前%.3f秒，复查收到时间=%s",
                          "、".join(check.codes), (check.until - check.received).total_seconds(), now.isoformat())
    targets = set(targets or ())
    bad, waiting, ages = _watch_status(now, quote_map, targets, errors)
    current = set(bad)
    persistent = current & _state["previous"]
    _state["previous"] = current
    if _state["scope"] != targets:
        _state.update(scope=targets, good=0)
    if bad or waiting:
        _state["good"] = 0
    if bad:
        age = freshest_quote_age(quote_map, now)
        if ages and max(ages) > QUOTE_LAG_ALERT_SECONDS:
            _state["worst"] = max(_state["worst"], max(ages))
        details = "、".join(c + " " + bad[c] for c in sorted(current, key=lambda c: (c not in targets, c)))
        source_times = {c: str(quote_timestamp(quote_map.get(c)) or "未知") for c in sorted(current)}
        logger().warning("盘中行情检查：%s；收到时间=%s，行情时间=%s", details, now.isoformat(), source_times)
        events = {(c, _watch_reason(bad[c])) for c in persistent}
        if events - _state["reported"]:
            reasons = {_watch_reason(detail) for detail in bad.values()}
            if reasons == {"时间超前"}:
                title = "⚠️ QMT行情时间超前，无法核验"
            elif reasons == {"时间戳缺失或无效"}:
                title = "⚠️ QMT行情时间戳缺失或无效"
            elif age is None:
                title = "⚠️ QMT参考行情无法核验"
            elif age > QUOTE_LAG_ALERT_SECONDS:
                title = "⚠️ QMT行情落后%.0f分钟" % (age / 60.0)
            else:
                title = "⚠️ QMT部分行情异常"
            note = ("超前报价不使用，建议核对系统与行情源时钟。" if "时间超前" in reasons
                    else "个股停牌或成交稀疏也可能导致报价不更新。" if "落后" in reasons else "")
            if _notify("system_error", title,
                       f"{now:%H:%M} {details}。{note}"
                       "买入逐股检查，14:55平仓逐只核验，收盘集合竞价仍检查价格和容量。"
                       "当前检查范围连续两次全部达到时效要求后再报恢复。", level="timeSensitive"):
                _state["alerted"] = True
                _state["reported"].update(events)
                return "alerted"
        return "unknown" if age is None else "lagging"
    if waiting:
        return "lagging"
    _state["good"] += 1
    if _state["alerted"] and _state["good"] >= CONFIRM_TICKS:
        worst = _state["worst"]
        history = f"此次落后最多约{worst / 60.0:.0f}分钟。" if worst else ""
        removed = {c for c, _ in _state["reported"]} - targets - set(QUOTE_WATCH_CODES)
        note = ("已退出检查范围或重新可读的项目：" + "、".join(sorted(removed)) + "。") if removed else ""
        if _notify("system_error", "✅ QMT当前检查范围行情已恢复",
                   f"{now:%H:%M} 五组参考股及当前持仓和计划连续两次均在{BUY_STALE_QUOTE_SECONDS:g}秒内，"
                   f"最旧报价{max(ages):.0f}秒前。{note}{history}", level="active"):
            _state.update(alerted=False, worst=0.0, reported=set())
            logger().info("盘中行情检查：当前范围已恢复（最旧报价%.0f秒前）", max(ages))
            return "recovered"
    return "ok"


def quote_watch_loop() -> None:
    """后台线程每分钟检查一次，异常只记日志，不影响交易。"""
    while True:
        try:
            quote_watch_tick()
        except Exception as exc:  # noqa: BLE001
            logger().warning("盘中行情检查异常（下一分钟再试）：%s", exc)
        time.sleep(QUOTE_WATCH_SECONDS)


__all__ = ["freshest_quote_age", "quote_watch_loop", "quote_watch_tick"]
