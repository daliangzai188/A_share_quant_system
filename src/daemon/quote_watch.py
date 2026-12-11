"""盘中行情落后检查（2026-12-10 起，用户要求：QMT行情线路12-07~12-10连续几天下午落后，盘中就要知道，不能等到收盘）。

交易时间（09:31~11:29、13:01~14:57）每分钟取几只成交连续的大票的实时行情，看其中最新的一只行情时间离现在多久：
连续两次报价过时或无法核验时告警，之后连续两次达到买入时效门槛才推恢复。
只读、只推送；到期卖出由平仓链按标的行情、价格边界和竞价容量独立处理；
按实时价的买入在行情超过30秒没更新时不挂单、等恢复再补，由各买入路径自己判断（src/quote_freshness.py，2026-12-11起）。
"""
from __future__ import annotations

import datetime
import time
from typing import Any

from src.quote_freshness import BUY_STALE_QUOTE_SECONDS, quote_timestamp
from src.utils.config import load_json_config
from src.utils.time_utils import BEIJING_TZ, now_beijing
from src.daemon.common import PROJECT_ROOT, _notify, is_trade_day, logger
from src.daemon.qmt import _qmt_get, _qmt_lock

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
    """返回最新的当日报价年龄。None表示全组行情无法核验。"""
    current = now.replace(tzinfo=BEIJING_TZ) if now.tzinfo is None else now.astimezone(BEIJING_TZ)
    stamps = (quote_timestamp((quote_map or {}).get(code)) for code in QUOTE_WATCH_CODES)
    latest = max((stamp for stamp in stamps if stamp and stamp.date() == current.date() and stamp <= current),
                 default=None)
    return (current - latest).total_seconds() if latest else None


def _fetch_quotes() -> Any:
    config = load_json_config(PROJECT_ROOT / "config" / "config.json")
    if not (config.get("broker_adapter_enabled") and config.get("qmt_enabled")):
        return None
    try:
        with _qmt_lock:
            return _qmt_get(config.get("broker", {})).get_full_tick(list(QUOTE_WATCH_CODES)) or {}
    except Exception as exc:
        logger().warning("盘中行情检查无法读取QMT报价：%s", exc)
        return {}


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
    if age is None or age > QUOTE_LAG_ALERT_SECONDS:
        _state["bad"] += 1
        _state["good"] = 0
        if age is None:
            title = "⚠️ QMT行情无法核验"
            detail = "参考股票均缺少有效的当日报价时间"
        else:
            _state["worst"] = max(float(_state["worst"]), age)
            title = "⚠️ QMT行情落后%.0f分钟" % (age / 60.0)
            detail = "参考股票里最新一只的行情也落后%.0f秒" % age
        logger().warning("盘中行情检查：%s（%s）", detail, "、".join(QUOTE_WATCH_CODES))
        if _state["bad"] >= CONFIRM_TICKS and not _state["alerted"]:
            _state["alerted"] = _notify(
                "system_error",
                title,
                f"{now:%H:%M} {detail}。按实时价买入仍需通过单只标的的行情时效检查。"
                f"14:55平仓逐只核验报价，收盘集合竞价补挂以价格和容量检查为准。"
                f"参考行情连续两次恢复到{BUY_STALE_QUOTE_SECONDS:g}秒内后会再推送。",
                level="timeSensitive",
            )
            if _state["alerted"]:
                return "alerted"
        return "unknown" if age is None else "lagging"
    _state["bad"] = 0
    if age > BUY_STALE_QUOTE_SECONDS:
        _state["good"] = 0
        return "lagging"
    _state["good"] += 1
    if _state["alerted"] and _state["good"] >= CONFIRM_TICKS:
        worst = float(_state["worst"])
        history = f"此次落后最多约{worst / 60.0:.0f}分钟。" if worst else ""
        if _notify(
            "system_error",
            "✅ QMT行情已恢复",
            f"{now:%H:%M} 参考股票的最新行情为{age:.0f}秒前，已连续两次达到时效要求。{history}",
            level="active",
        ):
            _state["alerted"] = False
            _state["worst"] = 0.0
            logger().info("盘中行情检查：QMT行情已恢复（最新行情%.0f秒前）", age)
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
