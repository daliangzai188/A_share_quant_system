"""盘中行情落后检查（2026-12-10 起，用户要求：QMT行情线路12-07~12-10连续几天下午落后，盘中就要知道，不能等到收盘）。

交易时间（09:31~11:29、13:01~14:57）每分钟取几只成交连续的大票的实时行情，看其中最新的一只行情时间离现在多久：
连续两次超过 QUOTE_LAG_ALERT_SECONDS 秒推一次“⚠️ QMT行情落后”，之后连续两次恢复推一次“✅ QMT行情已恢复”。
只读、只推送，不下单、不改交易；14:55到期卖出在行情过时时改收盘集合竞价，由 sell_pov 的收盘竞价旁路处理（2026-12-09起）；
按实时价的买入在行情超过30秒没更新时不挂单、等恢复再补，由各买入路径自己判断（src/quote_freshness.py，2026-12-11起）。
"""
from __future__ import annotations

import datetime
import time
from typing import Any

from src.utils.config import load_json_config
from src.utils.time_utils import now_beijing
from src.daemon.common import PROJECT_ROOT, _notify, is_trade_day, logger
from src.daemon.qmt import _qmt_get, _qmt_lock
from src.daemon.sell_pov import _quote_age_seconds

# 成交连续的大票：只要其中一只的行情是新的，就说明行情线路在走。
QUOTE_WATCH_CODES = ("600036.SH", "601318.SH", "000001.SZ", "300750.SZ")
QUOTE_WATCH_SECONDS = 60
QUOTE_LAG_ALERT_SECONDS = 120
CONFIRM_TICKS = 2
WINDOWS = ((datetime.time(9, 31), datetime.time(11, 29)), (datetime.time(13, 1), datetime.time(14, 57)))

_state: dict[str, Any] = {"day": "", "bad": 0, "good": 0, "alerted": False, "worst": 0.0}


def _in_window(now: datetime.datetime) -> bool:
    return is_trade_day(now.date()) and any(a <= now.time() < b for a, b in WINDOWS)


def freshest_quote_age(quote_map: Any, now: datetime.datetime) -> float | None:
    """几只参考股票里最新那一只的行情距现在多少秒；一只都拿不到行情时间时返回None（不作判断）。"""
    ages = [_quote_age_seconds((quote_map or {}).get(code), now) for code in QUOTE_WATCH_CODES]
    ages = [age for age in ages if age is not None]
    return min(ages) if ages else None


def _fetch_quotes() -> Any:
    config = load_json_config(PROJECT_ROOT / "config" / "config.json")
    if not (config.get("broker_adapter_enabled") and config.get("qmt_enabled")):
        return None
    with _qmt_lock:
        return _qmt_get(config.get("broker", {})).get_full_tick(list(QUOTE_WATCH_CODES))


def quote_watch_tick(now: datetime.datetime | None = None, quote_map: Any = None) -> str:
    """做一次检查，返回这一次的结论（测试用）。"""
    now = now or now_beijing()
    day = now.strftime("%Y%m%d")
    if _state["day"] != day:
        _state.update({"day": day, "bad": 0, "good": 0, "alerted": False, "worst": 0.0})
    if not _in_window(now):
        return "idle"
    if quote_map is None:
        quote_map = _fetch_quotes()
        if quote_map is None:
            return "disabled"
    age = freshest_quote_age(quote_map, now)
    if age is None:
        return "unknown"
    if age > QUOTE_LAG_ALERT_SECONDS:
        _state["bad"] += 1
        _state["good"] = 0
        _state["worst"] = max(float(_state["worst"]), age)
        logger().warning("盘中行情检查：QMT行情落后%.0f秒（参考股票里最新的一只）", age)
        if _state["bad"] >= CONFIRM_TICKS and not _state["alerted"]:
            _state["alerted"] = True
            _notify(
                "system_error",
                "⚠️ QMT行情落后%.0f分钟" % (age / 60.0),
                "%s 检查到QMT实时行情落后约%.0f分钟（%s里最新的一只也是%.0f秒前的行情），可能是行情站点或线路慢。"
                "盘中看到的价格可能是旧的：14:55到期卖出会自动改走收盘集合竞价（成交价=收盘价）；按实时价的买入（ACE/M/L开盘补仓、"
                "E延迟开仓、D）行情超过30秒没更新就不挂单，等行情恢复再补（开盘补仓仍到10:30收口，E仍到13:30截止）。行情恢复会再推送；"
                "不用手动换行情站点（几个站点都落后过，多半是跨境网络问题）。" % (
                    now.strftime("%H:%M"), age / 60.0, "、".join(QUOTE_WATCH_CODES), age),
                level="timeSensitive",
            )
            return "alerted"
        return "lagging"
    _state["good"] += 1
    _state["bad"] = 0
    if _state["alerted"] and _state["good"] >= CONFIRM_TICKS:
        _state["alerted"] = False
        logger().info("盘中行情检查：QMT行情已恢复（最新行情%.0f秒前）", age)
        _notify(
            "system_error",
            "✅ QMT行情已恢复",
            "%s 检查到QMT实时行情已恢复正常（最新行情%.0f秒前）；今天落后最多约%.0f分钟。" % (
                now.strftime("%H:%M"), age, float(_state["worst"]) / 60.0),
            level="active",
        )
        return "recovered"
    return "ok"


def quote_watch_loop() -> None:
    """后台线程：每分钟检查一次；任何异常只记日志，不影响交易。"""
    while True:
        try:
            quote_watch_tick()
        except Exception as exc:  # noqa: BLE001
            logger().warning("盘中行情检查异常（下一分钟再试）：%s", exc)
        time.sleep(QUOTE_WATCH_SECONDS)


__all__ = ["freshest_quote_age", "quote_watch_loop", "quote_watch_tick"]
