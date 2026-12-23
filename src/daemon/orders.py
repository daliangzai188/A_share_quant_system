"""委托确认与撤单：轮询确认真实成交、撤单。

由 scripts/trading_daemon.py 按职责纯搬移拆出（2026-11-14，项目优化第4步）；分层规则见 src/daemon/__init__.py。
"""
from __future__ import annotations

import datetime
import math
import time
from typing import Any, Callable

from src.utils.config import load_json_config
from src.utils.time_utils import now_beijing
from src.market_rules import order_cancel_allowed
from src.quote_freshness import OPEN_QUOTE_WAIT_END
from src.portfolio_ace_m import M_LEG
from src.daemon.common import PROJECT_ROOT, _fmt_wan, _notify, logger
from src.daemon.state import _exit_account_fingerprint, _record_live_buy, _trade_intent_store
from src.daemon.qmt import _qmt_get, _qmt_lock


def _confirm_fill(
    broker_cfg: dict,
    order_id: str,
    expected_qty: int,
    tag: str,
    *,
    timeout_sec: float | None = None,
    poll_sec: float | None = None,
) -> "OrderFill":
    """轮询确认委托成交情况。受理(accepted)不等于成交(filled)，此处确认真实成交股数与均价。

    - fill_confirm_enabled=False 时返回"乐观全成"（avg_price=0，调用方回退到参考价）。
    - 每次轮询单独加锁、轮询间隔释放锁，不会长时间阻塞账户轮询线程。
    """
    from src.broker_adapter import OrderFill

    log = logger()
    config = load_json_config(PROJECT_ROOT / "config" / "config.json")
    lt = config.get("live_trade", {})

    if not lt.get("fill_confirm_enabled", True):
        return OrderFill(order_id=str(order_id), filled_qty=int(expected_qty),
                         is_terminal=True, is_filled=True, status_text="确认已禁用")

    timeout = float(timeout_sec if timeout_sec is not None else lt.get("fill_confirm_timeout_sec", 60))
    poll = max(1.0, float(poll_sec if poll_sec is not None else lt.get("fill_confirm_poll_sec", 3)))
    # 集合竞价时段（09:15~09:25）挂的单要到09:25集中撮合才有成交回报，
    # 固定60秒超时必然误报"未成交"（如逾期持仓09:20清理挂单）。
    # 确认窗口自动延长到09:25:20之后，避免虚假critical告警。
    now_t = now_beijing()
    if datetime.time(9, 15) <= now_t.time() < datetime.time(9, 25):
        auction_done = now_t.replace(hour=9, minute=25, second=20, microsecond=0)
        wait_to_auction = (auction_done - now_t).total_seconds()
        if wait_to_auction + 10 > timeout:
            timeout = wait_to_auction + 10
            log.info("[%s] 集合竞价时段挂单，成交确认窗口延长至09:25:30（%.0f秒）", tag, timeout)
    # 收盘集合竞价(14:57~15:00)申报的单要到15:00统一撮合才有成交回报,
    # 同款自动延长确认窗口(收盘竞价旁路=14:57:05挂单拿收盘价的场景)。
    elif datetime.time(14, 56, 30) <= now_t.time() < datetime.time(15, 0):
        close_done = now_t.replace(hour=15, minute=0, second=20, microsecond=0)
        wait_to_close = (close_done - now_t).total_seconds()
        if wait_to_close + 10 > timeout:
            timeout = wait_to_close + 10
            log.info("[%s] 收盘集合竞价时段挂单，成交确认窗口延长至15:00:30（%.0f秒）", tag, timeout)
    deadline = time.monotonic() + timeout
    last_fill = OrderFill(order_id=str(order_id))

    while True:
        try:
            with _qmt_lock:
                adapter = _qmt_get(broker_cfg)
                last_fill = adapter.get_order_fill(order_id)
        except Exception as e:
            log.warning("[%s] 成交确认查询异常 order_id=%s：%s", tag, order_id, e)

        if expected_qty > 0 and last_fill.filled_qty >= expected_qty:
            return last_fill
        if last_fill.is_terminal:
            return last_fill
        if time.monotonic() >= deadline:
            log.warning("⚠️ [%s] 成交确认超时（%.0f秒）order_id=%s 已成%d/%d股 状态=%s",
                        tag, timeout, order_id, last_fill.filled_qty, expected_qty,
                        last_fill.status_text)
            return last_fill
        time.sleep(poll)


def _format_order_fill_detail(fill: Any) -> str:
    """把券商委托终态尽量转成可读说明，尤其用于废单排查。"""
    raw = fill.raw if isinstance(getattr(fill, "raw", None), dict) else {}
    detail_parts = [
        f"状态码={getattr(fill, 'status_code', '')}",
        f"状态={getattr(fill, 'status_text', '')}",
        f"已成={getattr(fill, 'filled_qty', 0)}股",
    ]
    interesting_keywords = (
        "error", "err", "fail", "失败", "废", "拒",
        "msg", "message", "remark", "memo", "note", "status", "reason",
        "m_str", "order", "entrust",
    )
    extra: list[str] = []
    for key, value in raw.items():
        if value in {None, ""}:
            continue
        key_text = str(key)
        if any(word.lower() in key_text.lower() for word in interesting_keywords):
            extra.append(f"{key_text}={value}")
    if extra:
        detail_parts.append("原始字段：" + "；".join(extra[:12]))
    return "；".join(detail_parts)


def _try_cancel_order(
    broker_cfg: dict,
    order_id: str,
    ts_code: str,
) -> None:
    try:
        with _qmt_lock:
            adapter = _qmt_get(broker_cfg)
            ok = adapter.cancel_order(order_id)
        logger().info("撤单 %s（%s）请求%s", ts_code, order_id, "已提交" if ok else "失败")
    except Exception as e:
        logger().warning("撤单 %s（%s）异常：%s", ts_code, order_id, e)


def _ml_reported_quantity(fill: Any, expected: int) -> int | None:
    """委托累计量可能领先于成交明细。不能把委托缺字段当作已成零股。"""
    raw = getattr(fill, "raw", None) or {}
    for key in ("traded_volume", "m_nVolumeTraded", "m_nTradedVolume", "traded_qty", "deal_volume"):
        value = raw.get(key)
        if value is not None and value != "":
            quantity = float(value)
            if not quantity.is_integer() or not 0 <= quantity <= expected:
                raise ValueError("竞价委托累计成交量无效")
            return int(quantity)
    return None


def _record_ml_auction_fill(
    item: dict[str, Any], leg: str, today_str: str, filled: int, avg: float, before_open: bool,
) -> None:
    """按单号记累计已确认部分，保留原单至终态。其后增量由 record_buy 按累计量更新同一笔。"""
    # 开盘后才确认的均价可能包含连续竞价成交，不能用于确定开盘价或追价上限。
    opening = avg if before_open else 0.0
    if filled > int(item.get("auction_filled_qty", 0) or 0):
        channel = leg + "竞价开仓"
        _record_live_buy(
            recovery_context=channel, order_id=str(item["auction_order_id"]), ts_code=str(item["ts_code"]),
            name=str(item.get("name", "")), signal_date=str(item.get("signal_date", "")),
            buy_date=today_str, shares=filled, buy_price=avg, strategy_leg=leg, exit_n_days=1,
            benchmark_open=opening, execution_channel=channel, planned_order_qty=int(item["auction_qty"]),
            planned_exit_date_override=str(item.get("exit_date", "")), exit_rule="FIXED_T2_CLOSE",
        )
        item.update(auction_filled_qty=filled, auction_open_price=opening)
    item["auction_cost"] = filled * avg


def _settle_ml_auction(item: dict[str, Any], broker_cfg: dict, today_str: str, leg: str, *, closing: bool = False) -> bool:
    """竞价转 POV 的唯一交接点。原单未核清时保留单号和预留，不允许重选或补买。"""
    if item.get("stage") != "auction":
        return True
    code = str(item.get("ts_code", ""))
    order_id = str(item.get("auction_order_id", "") or "")
    expected = int(item.get("auction_qty", 0) or 0)
    if not code or not order_id or expected <= 0:
        logger().error("[%s] 竞价原单信息不完整，暂停补仓。", leg)
        return False

    # 09:26 只查。开盘或重启后的首片重查仍有残单才尝试撤，撤单请求成功不代表已撤。
    before_open = now_beijing().time() < datetime.time(9, 30)
    for attempt in range(2):
        try:
            with _qmt_lock:
                fill = _qmt_get(broker_cfg).get_order_fill(order_id)
            if fill is None:
                raise ValueError("无委托回报")
            filled = int(fill.filled_qty)
            avg = float(getattr(fill, "avg_price", 0.0) or 0.0)
        except Exception as exc:
            logger().warning("[%s] %s 竞价结果未知，保留原单：%s", leg, code, exc)
            return False
        status = getattr(fill, "status_code", None)
        seen = max(int(item.get("auction_seen_qty", 0)), int(item.get("auction_filled_qty", 0)), filled)
        if getattr(fill, "is_filled", False) or status == 56:
            seen = max(seen, expected)
        elif status == 53:
            seen = max(seen, 1)
        item["auction_seen_qty"] = seen
        try:
            reported = _ml_reported_quantity(fill, expected)
        except (ValueError, TypeError, AttributeError, OverflowError) as exc:
            logger().warning("[%s] %s 竞价委托已成量异常，暂停补仓：%s", leg, code, exc)
            return False
        item["auction_seen_qty"] = max(seen, reported or 0)
        if (not 0 <= filled <= expected or filled < seen or reported is not None and reported != filled
                or filled > 0 and (not math.isfinite(avg) or avg <= 0)):
            logger().warning("[%s] %s 竞价回报未对齐，委托已成%s，明细%d股，暂停补仓。", leg, code, reported, filled)
            return False
        if filled:
            _record_ml_auction_fill(item, leg, today_str, filled, avg, before_open)
        if bool(getattr(fill, "is_terminal", False)):
            break
        if attempt or closing or before_open or filled == expected or not order_cancel_allowed(now_beijing()):
            logger().info("[%s] %s 竞价原单未终态，保留待确认，禁止叠加。", leg, code)
            return False
        _try_cancel_order(broker_cfg, order_id, code)
        time.sleep(2)

    if filled:
        _notify("buy_result", f"✅ {leg}竞价成交" if before_open else f"✅ {leg}竞价委托成交确认",
                f"策略={leg} {code} {item.get('name', '')} 成交{filled}股 @{avg:.2f}，"
                f"金额{_fmt_wan(filled * avg)}；计划{str(item.get('exit_date', ''))[4:]}收盘卖出。")
    elif leg == M_LEG:
        item["tried"] = []  # 未涨停仍可选中原票，涨停才递补
    item["stage"] = "pov" if filled else "select"
    return True


def _adopt_submitted_auction(leg: str, today_str: str) -> dict[str, Any] | None:
    """报出竞价单之后、存状态之前程序重启：按账本里的原单接回今天的记录，不重报、不重复买（2026-12-23起）。

    没有这一步，09:26 会当成“还没买”重新选股补满目标，竞价单成交后就买了两遍。目标金额只认原单冻结的金额
    （不超过原来的预算），竞价没成交时照常回到开盘选股、重新定仓。
    """
    rows = [row for row in _trade_intent_store().list_active_intents(account_fingerprint=_exit_account_fingerprint(), side="BUY")
            if row["business_date"] == today_str and row["strategy_leg"] == leg
            and str(row["source_key"]).startswith(leg + "_AUCTION|") and row["broker_order_id"]]
    if not rows:
        return None
    row = rows[-1]
    qty, price, order_id = int(row["target_qty"]), float(row["limit_price"]), str(row["broker_order_id"])
    logger().warning("[%s] 程序重启前已报出竞价单 %s %s %d股 限价%.2f，接回原单，不重复报。", leg, order_id, row["ts_code"], qty, price)
    return {"ts_code": str(row["ts_code"]), "name": str(row["metadata"].get("name", "")), "signal_date": str(row["signal_date"]),
            "exit_date": str(row["planned_exit_date"]), "target_amount": qty * price, "stage": "auction",
            "order_ids": [order_id], "auction_order_id": order_id, "auction_qty": qty, "auction_price": price,
            "filled_qty": 0, "cost_amt": 0.0, "tried": [], "slice_no": 0, "open_price": 0.0, "done": False}


# L、M 补仓单撤单后最多再等多久拿最终成交数：撤单请求受理不代表已撤（同 A/C 补仓）。
# 开盘阶梯挂单在下一片前15秒撤（LADDER_HOLD_MARGIN_SECONDS），12秒内等完，不耽误 09:35:10 那一片。
REFILL_CANCEL_CONFIRM_SECONDS = 12


def _refill_slice_failed(leg: str, item: dict[str, Any], exc: Exception, orders_before: int) -> bool:
    """L、M 补仓某一片出错：只放弃这一片，单号、片数、已成交照常保存，下一片继续（2026-12-23起，同 A/C）。

    以前整个补仓线程直接停掉，只写一行日志：剩余买入没了没人知道，已成交的部分也要等重启才记账。
    返回 True：开盘头一分钟、这一片还没报出委托，几秒后就重试，不算一片。连续两片出错才推送。
    """
    retry = len(item.get("order_ids") or []) == orders_before and now_beijing().time() < OPEN_QUOTE_WAIT_END
    logger().error("[%s POV] %s 这一片执行出错，进度已保留，%s：%s", leg, item.get("ts_code", ""),
                   "几秒后重试" if retry else "下一片继续", exc)
    if retry:
        item["open_quote_pending"] = True
        return True
    item["slice_errors"] = int(item.get("slice_errors", 0) or 0) + 1
    item["error_streak"] = int(item.get("error_streak", 0) or 0) + 1
    if item["error_streak"] == 2:
        _notify("system_error", f"⚠️ {leg}开盘补仓连续两片出错",
                f"{item.get('ts_code', '')} {item.get('name', '')}：{exc}。系统每5分钟继续试，10:30收口；已成交的部分照常记账。",
                level="timeSensitive")
    return False


def _refill_thread_stopped(leg: str, exc: Exception, finalize: Callable[[str], None]) -> None:
    """L、M 补仓线程意外停止：按已确认的成交收口（只记账，不再下单），推送并打电话（同 A/C）。"""
    logger().error("[%s POV] 线程异常退出：%s", leg, exc)
    try:
        finalize("补仓线程异常退出，按已成交收口")
        tail = "已成交的部分已记账，按计划卖出。"
    except Exception as again:
        logger().error("[%s POV] 异常退出后收口也失败，重启后会按已成交补记：%s", leg, again)
        tail = "已成交的部分还没记账，程序重启后会自动补记，请告诉 Claude 核对。"
    _notify("system_error", f"❌ {leg}开盘补仓线程异常", f"{leg}补仓线程出错停止：{exc}。剩余买入已停止，今天仓位可能不满。{tail}",
            level="critical", call=True)
