"""QMT连接与账户：建连/退避/重连、唯一执行通道、账户快照校验、账户心跳、本地与券商对账、
启动时按券商事实恢复交易意图和持仓。

由 scripts/trading_daemon.py 按职责纯搬移拆出（2026-11-14，项目优化第4步）；分层规则见 src/daemon/__init__.py。
"""
from __future__ import annotations

import copy
import datetime
import csv
import dataclasses
import json
import math
import os
import threading
import time
import uuid
from types import SimpleNamespace
from typing import Any

from src.utils.config import load_json_config, mkdir_p
from src.utils.time_utils import BEIJING_TZ, now_beijing, today_beijing
from src.quote_freshness import (
    OPEN_QUOTE_RETRY_SECONDS,
    OPEN_QUOTE_WAIT_END,
    QuoteBlock,
    buy_quote_block,
    opening_auction_quote_pending,
    quote_timestamp,
)
from src.broker_execution_service import IntentBrokerExecutionService
from src.qmt_adapter import ACTIVE_ORDER_STATUSES, BrokerPositionsUnknownError
from src.trade_recovery import RecoveryOutcome, TradeRecoveryCoordinator, normalize_broker_positions
from qmt_inner.protocol import link_down_status
from src.portfolio_ace_m import ACE_FULL_TARGET_PCT, L_LEG, M_LEG
from src.daemon.common import (
    PROJECT_ROOT,
    _ACCOUNT_STATUS_DAILY_CACHE,
    _PROCESS_RECOVERY_EVENT,
    _clear_qmt_last_success,
    _critical_execution_state_failure,
    _fmt_position_time,
    _is_socket_resource_exhausted,
    _load_qmt_last_success,
    _mask_account,
    _normalize_ts_code,
    _notify,
    _notify_async,
    _notify_once_per,
    _positions_file_lock,
    _request_process_recovery,
    _save_qmt_last_success,
    _track_execution,
    _ts_code_aliases,
    is_trade_day,
    logger,
    prev_n_trade_days,
    write_broker_health,
    write_heartbeat,
)
from src.daemon.state import (
    _exit_account_fingerprint,
    _exit_in_flight_local_order_ids,
    _load_exit_execution_state,
    _pov_load_state,
    _qmt_execution_init_lock,
    _recover_sell_price_from_fills,
    _strategy_identity_aliases,
    _trade_intent_store,
    load_pending_buys,
    load_positions,
    record_buy,
    restore_ghost_cleared_strategy_positions,
    save_positions,
)
from src.daemon.plans import _maybe_resume_pipeline_after_trade, has_open_local_position


_DAEMON_BOOT_ID = uuid.uuid4().hex


def qmt_is_critical_window() -> bool:
    """判断 QMT 心跳是否处于必须严格告警的窗口。

    非交易日/夜间 QMT 账户查询偶发卡住很常见，不能按一次超时就推送“账户断连”。
    但交易日前后、持仓中、盘前买单待确认时，QMT 可用性会直接影响买卖执行，
    必须保持严格检测和快速重连。
    """
    now = now_beijing()
    if has_open_local_position() or load_pending_buys():
        return True
    if not is_trade_day(now.date()):
        return False
    return datetime.time(9, 0) <= now.time() <= datetime.time(15, 10)


_broker_missing_streak: dict[str, int] = {}   # {ts_code: 连续查无此票的次数}

# 本系统卖单在途时，券商持仓没了多半是自家卖单已经成交（2026-11-19扬子新材：13:08止盈单
# 在涨停价成交，心跳30秒内先按“手动卖出”关了仓、卖出价记成0；止盈线程5分钟查一轮，再来时
# 仓已关，成交价就丢了）。这种情况先等卖单自己按券商成交价回写，最多等这么久，超时才按原规则。
OWN_EXIT_GRACE_SEC = 600.0
_own_exit_missing_since: dict[str, list[Any]] = {}   # {ts_code: [开始等的时刻, 是否已提示超时]}


def _waiting_for_own_exit_fill(code: str, name: str, rows: list[dict[str, Any]], in_flight: set[str] | None) -> bool:
    """这只票今天有本系统卖单在途：在宽限期内先不按手动卖出关仓。"""

    if not in_flight or not any(str(pos.get("order_id", "")) in in_flight for pos in rows):
        _own_exit_missing_since.pop(code, None)
        return False
    now = time.monotonic()
    state = _own_exit_missing_since.get(code)
    if state is None:
        _own_exit_missing_since[code] = [now, False]
        logger().warning(
            "⏳ [逐票同步] %s %s 券商已无此持仓，本系统今天有卖单在途（多半已成交）；"
            "先等卖单按券商成交价回写，最多等%d分钟，暂不按手动卖出关仓。",
            code, name, int(OWN_EXIT_GRACE_SEC // 60),
        )
        return True
    if now - state[0] < OWN_EXIT_GRACE_SEC:
        return True
    if not state[1]:
        state[1] = True
        logger().warning(
            "⚠️ [逐票同步] %s %s 等了%d分钟卖单仍未回写成交，按原规则继续核对；"
            "关仓后收盘核对会用QMT当天成交补卖出价。",
            code, name, int(OWN_EXIT_GRACE_SEC // 60),
        )
    return False


def _notify_manual_exit(code: str, name: str, rows: list[dict[str, Any]], detected_at: str) -> None:
    """每只已保存结案的股票发一次；正文含代码，避免不同股票共用节流键。"""
    try:
        shares = sum(int(row.get("shares") or 0) for row in rows)
        legs = "/".join(sorted({str(row.get("strategy_leg") or "未知") for row in rows}))
        sent = _notify(
            "sell_success", "⚠️ 持仓在系统外卖出，已按手动卖出结案",
            f"{code} {name}｜策略腿 {legs}｜合计 {shares} 股｜发现时间（北京时间）{detected_at}。\n"
            "本系统没有卖出这只股票；14:55 不再卖出；卖出价等券商成交记录补记",
            level="timeSensitive",
        )
        if not sent:
            logger().warning("[逐票同步] %s 手动卖出结案通知未确认送达。", code)
    except Exception as exc:
        # 通知失败不能影响已保存的结案或后续股票；异常原文可能包含推送地址。
        logger().warning("[逐票同步] %s 手动卖出结案通知失败（%s）。", code, type(exc).__name__)


def reconcile_missing_local_positions(
    broker_positions: Any,
    source: str,
    *,
    snapshot_complete: bool = False,
) -> int:
    """逐票同步:本地 open 但券商连续 N 次查无此票 → 标 closed(2026-07-23 用户要求)。

    背景(京基智农事故):原 clear_local_positions_when_broker_empty 只在【全账户
    空仓】才触发。账户有打新中签可转债等外部持仓时永不空仓,导致手动卖出的策略
    持仓(如京基智农 B 腿 manual_exit)在券商侧已消失、本地却永远 open,持续
    BLOCK 次日开仓、卡住整个组合。改为逐票核对:某本地持仓 ts_code 连续
    broker_missing_confirm_count(默认3)次不在券商持仓集合里 → 标 closed。

    安全三重(与全账户清理同等严格):
      ① 调用方必须保证 query_positions() 成功(接口失败/QMT未启用严禁调用);
      ② 只有账户+持仓快照通过结构、code与资产自洽校验后才累计；
         连续 N 次完整快照均缺票，才按用户手动处理同步；
      ③ 当日买入(buy_date==今日)持仓豁免——QMT 可能尚未同步新成交,不误标。
    券商侧仍在的票即时归零其计数;标 closed 保留原字段并打同步来源标记。
    """
    with _positions_file_lock:
        positions = load_positions()
        open_like = [p for p in positions
                     if str(p.get("status", "")).lower() in {"open", "sell_pending"}]
        if not open_like:
            _broker_missing_streak.clear()
            _own_exit_missing_since.clear()
            return 0
        if not snapshot_complete:
            logger().error(
                "⚠️ [逐票同步] 本轮券商快照未完成结构/code/资产自洽认证，"
                "不累计本地持仓缺失次数（来源=%s）。",
                source,
            )
            return 0
        try:
            cfg = load_json_config(PROJECT_ROOT / "config" / "config.json")
            need = max(
                int(cfg.get("live_trade", {}).get("broker_missing_confirm_count", 3)),
                3,
            )
        except Exception:
            need = 3
        # 券商侧全部持仓的别名集合(volume>0)
        broker_aliases: set[str] = set()
        for bp in (broker_positions or []):
            if int(getattr(bp, "volume", 0) or 0) > 0:
                broker_aliases.update(_ts_code_aliases(getattr(bp, "ts_code", "")))
        today = today_beijing().strftime("%Y%m%d")
        now_str = now_beijing().strftime("%Y-%m-%d %H:%M:%S")
        changed = 0
        manual_exits = []
        rows_by_code: dict[str, list[dict[str, Any]]] = {}
        for pos in open_like:
            code = _normalize_ts_code(pos.get("ts_code", ""))
            if code:
                rows_by_code.setdefault(code, []).append(pos)
        seen_codes = set(rows_by_code)
        in_flight: set[str] | None = None
        in_flight_loaded = False
        for code, rows in rows_by_code.items():
            in_broker = any(al in broker_aliases for al in _ts_code_aliases(code))
            if in_broker:
                _broker_missing_streak.pop(code, None)   # 券商重新出现→立即归零
                _own_exit_missing_since.pop(code, None)
                continue
            if any(str(pos.get("buy_date", "")) == today for pos in rows):
                continue   # 当日买入豁免:QMT 可能延迟,不误标
            name = str(rows[0].get("name", "") or "")
            if not in_flight_loaded:   # 只在真有票缺失时才读退出状态
                in_flight = _exit_in_flight_local_order_ids(today)
                in_flight_loaded = True
            if _waiting_for_own_exit_fill(code, name, rows, in_flight):
                _broker_missing_streak.pop(code, None)
                continue
            # 同一股票可能有竞价+POV多条分片。本轮完整快照只能累计一次，
            # 不能按本地分片条数累计而在一次查询内提前达到3次。
            _broker_missing_streak[code] = _broker_missing_streak.get(code, 0) + 1
            n = _broker_missing_streak[code]
            if n < need:
                logger().warning(
                    "⚠️ [逐票同步] %s %s 券商完整快照查无此持仓"
                    "(本地%d条分片仍open,第%d/%d次,来源=%s)。"
                    "暂不同步；连续%d次完整快照均缺失后才按手动处理标closed。",
                    code, name, len(rows), n, need, source, need,
                )
                continue
            for pos in rows:
                pos["status"] = "closed"
                pos["sell_date"] = pos.get("sell_date") or today
                pos["sell_price"] = _recover_sell_price_from_fills(pos)
                pos["ghost_cleared_at"] = now_str
                pos["ghost_clear_source"] = f"逐票同步-{source}"
                pos["broker_confirmed_absent"] = True
                pos["broker_confirmed_absent_at"] = now_str
                pos["ghost_clear_reason"] = (
                    f"QMT连续{need}次完整且资产自洽的账户/持仓快照确认无此股票"
                    "（按手动卖出/已平仓同步）"
                )
                changed += 1
            _broker_missing_streak.pop(code, None)
            logger().warning(
                "🧹 [逐票同步] %s %s 券商连续%d次完整快照均查无此持仓，"
                "已将本地%d条分片标closed(来源=%s)，按手动处理解除开仓占用。",
                code, name, need, len(rows), source,
            )
            manual_exits.append((code, name, rows))
        # 清理已消失(已 closed 或不再 open)的 code 的计数,防泄漏
        for code in list(_broker_missing_streak):
            if code not in seen_codes:
                _broker_missing_streak.pop(code, None)
        for code in list(_own_exit_missing_since):
            if code not in seen_codes:
                _own_exit_missing_since.pop(code, None)
        if changed:
            try:
                save_positions(positions)
            except Exception as exc:
                _critical_execution_state_failure(
                    f"逐票同步本地持仓({source})",
                    exc,
                )
    if changed:
        _track_execution("rebuild_summary")
        # 逐票同步可能正是尾盘卖出后最先确认“券商已无持仓”的路径。
        # 本地到期仓已经关闭时必须立刻解除交易优先暂停，不能继续每15秒
        # 打印“等待平仓”直到守护进程重启。
        _maybe_resume_pipeline_after_trade()
        # 先持久化并释放持仓锁、恢复流水线，再推送，避免保存失败时误报已结案。
        for code, name, rows in manual_exits:
            _notify_manual_exit(code, name, rows, now_str)
    return changed


def clear_local_positions_when_broker_empty(
    source: str,
    *,
    snapshot_complete: bool = False,
) -> int:
    """兼容旧调用名；空账户也统一走逐股票、连续3次完整快照状态机。"""

    return reconcile_missing_local_positions(
        [],
        source,
        snapshot_complete=snapshot_complete,
    )


def reconcile_positions_with_broker() -> None:
    """收盘全量对账：比对本地 positions.json(open) 与券商实际持仓，差异告警。

    只读不改账（避免误判自动改账带来风险），发现差异打日志 + Bark 告警，由人工核对。
    覆盖逐单成交确认漏掉的边角：成交确认超时后才成交、手动交易、券商端撤废修正等。
    """
    log = logger()
    try:
        config = load_json_config(PROJECT_ROOT / "config" / "config.json")
        qmt_on = bool(config.get("broker_adapter_enabled")) and bool(config.get("qmt_enabled")) \
            and bool(config.get("broker", {}).get("enabled"))
    except Exception as e:
        log.error("[收盘对账] 读取配置失败：%s", e)
        return

    if not qmt_on:
        log.info("[收盘对账] QMT 未启用，跳过。")
        return

    log.info("===== 收盘持仓对账 =====")
    broker_cfg = config.get("broker", {})

    # 券商实际持仓（volume>0）
    try:
        with _qmt_lock:
            adapter = _qmt_get(broker_cfg)
            broker_positions = adapter.query_positions()
    except Exception as e:
        log.error("[收盘对账] 查询券商持仓失败：%s", e)
        _notify("reconcile", "⚠️ 收盘对账失败", "查询券商持仓失败，无法核对账实一致，请回终端检查。",
                level="timeSensitive")
        return

    broker_map: dict[str, dict[str, Any]] = {}
    for bp in broker_positions:
        vol = int(getattr(bp, "volume", 0) or 0)
        if vol <= 0:
            continue
        code = str(getattr(bp, "ts_code", ""))
        broker_map[code] = {"volume": vol, "name": str(getattr(bp, "name", ""))}

    # 本地 open 持仓按 ts_code 汇总股数
    local_map: dict[str, dict[str, Any]] = {}
    for p in load_positions():
        if str(p.get("status", "")).lower() not in {"open", "sell_pending"}:
            continue
        code = str(p.get("ts_code", ""))
        entry = local_map.setdefault(code, {"shares": 0, "name": str(p.get("name", ""))})
        entry["shares"] += int(p.get("shares", 0) or 0)

    diffs: list[str] = []
    for code in sorted(set(local_map) | set(broker_map)):
        local_qty = local_map.get(code, {}).get("shares", 0)
        broker_qty = broker_map.get(code, {}).get("volume", 0)
        name = local_map.get(code, {}).get("name") or broker_map.get(code, {}).get("name", "")
        if local_qty == broker_qty:
            continue
        if local_qty > 0 and broker_qty == 0:
            diffs.append(f"{code} {name} 本地{local_qty}股/券商无（已卖未标记或幽灵持仓）")
        elif broker_qty > 0 and local_qty == 0:
            diffs.append(f"{code} {name} 券商{broker_qty}股/本地无（实际持有未记账）")
        else:
            diffs.append(f"{code} {name} 数量不符 本地{local_qty}/券商{broker_qty}")

    if not diffs:
        log.info("✅ [收盘对账] 账实一致：本地与券商持仓完全匹配（共%d只）。", len(broker_map))
        return

    for d in diffs:
        log.warning("⚠️ [收盘对账] 差异：%s", d)
    summary = "；".join(diffs[:5])
    if len(diffs) > 5:
        summary += f"；…共{len(diffs)}处"
    _notify("reconcile", "⚠️ 收盘对账发现差异",
            f"本地与券商持仓不一致：{summary}。请回终端核对并手动修正。",
            level="timeSensitive")


_qmt_reconnect_count: int = 0       # 累计重连次数，成功后归零
_qmt_transport_busy_count: int = 0  # 内置文件通道连续占用次数；不等同账户断连
_qmt_adapter: Any = None             # 持久连接，程序生命周期内保持
_qmt_execution_service: IntentBrokerExecutionService | None = None
_qmt_last_verified_at: str = ""      # 最近一次 query_account/query_positions 成功时间
_last_account_has_position: bool = False  # 最近一次券商账户心跳是否确认有持仓
_qmt_lock = threading.RLock()        # 保护 _qmt_adapter 并发访问（可重入：平仓路径内嵌撤止盈单）

# QMT建连是有资源成本的操作。xtquant在connect=-1时不一定能立即释放
# WaitingFreeWriter/套接字；因此所有业务线程共用同一个进程级退避门，
# 禁止账户心跳、买单确认、POV等在连接故障时各自密集新建会话。
_qmt_connect_failure_streak: int = 0
_qmt_connect_retry_not_before: float = 0.0
_qmt_connect_last_error: str = ""


class QMTReconnectBackoffError(RuntimeError):
    """上一次QMT建连已失败，当前仍在统一退避窗口。"""


def _is_qmt_inner_file_transport_busy(error: BaseException) -> bool:
    """识别内置 spool 的 Windows 文件占用，避免主动拆掉仍正常的QMT会话。"""
    winerror = getattr(error, "winerror", None)
    if not isinstance(error, PermissionError) and winerror not in {5, 32, 33}:
        return False
    normalized = str(error).lower().replace("\\", "/")
    return "/qmt_inner/spool/" in normalized


# 内置桥接失联告警与恢复必须成对：推过🛑就一定要推✅，否则用户只看到失联、
# 看不到自愈（2026-09-23 08:51告警、08:52恢复却静默，用户等了71分钟才看到例行播报）。
# 进程内保存即可：daemon若在失联期间重启，keeper会另外推“程序与账户已恢复正常”。
_qmt_inner_outage: dict[str, Any] = {}
# 客户端现场与失联告警同频刷新：首次失联立即查，之后每次重复告警前更新一次。
_QMT_CLIENT_DIAGNOSIS_INTERVAL_SEC = 1800


def _is_qmt_inner_heartbeat_stale(error: BaseException | str) -> bool:
    """兼容原始错误及连接退避包装；心跳失效不能推断为客户端崩溃或未登录。"""
    return "qmt inner bridge heartbeat is stale" in str(error).lower()


def _qmt_client_processes() -> list[dict[str, Any]] | None:
    from src.qmt_client_probe import list_qmt_client_processes

    return list_qmt_client_processes()


def _diagnose_qmt_client(log: Any) -> dict[str, str]:
    """只读查看客户端进程现场并写日志，作为每次失联的证据。

    2026-09-15~09-28客户端每天08:51/20:52自行重启，遇到验证码时停在登录页，
    桥接一直断到人工登录。告警必须说清是"要人工登录"还是"模型没在运行"。
    查询失败只记日志，不影响原有阻断和告警。
    """
    try:
        from src.qmt_client_probe import classify_qmt_client_state, describe_processes

        processes = _qmt_client_processes()
        last_verified = None
        if _qmt_last_verified_at:
            last_verified = datetime.datetime.strptime(
                _qmt_last_verified_at, "%Y-%m-%d %H:%M:%S"
            ).replace(tzinfo=BEIJING_TZ)
        diagnosis = classify_qmt_client_state(processes, last_verified_at=last_verified)
        log.warning(
            "QMT客户端现场：%s。%s（%s；最后验证成功=%s）",
            diagnosis["summary"], diagnosis["action"],
            describe_processes(processes), _qmt_last_verified_at or "本进程尚未验证成功",
        )
        return diagnosis
    except Exception as exc:
        log.warning("QMT客户端现场查询失败（不影响交易阻断）：%s", exc)
        return {}


def _record_qmt_inner_heartbeat_stale(error: BaseException, log: Any) -> bool:
    """内置模型无新心跳时明确告警，保留现场，等待本机模型恢复。

    重启外部daemon无法启动客户端内的模型，更不能代替登录。此处只记录
    不可用状态和限频告警，不启动/停止客户端，不放宽交易门禁。
    夜间也必须提示一次，避免失联整夜直到次日开盘才暴露。
    """
    if not _is_qmt_inner_heartbeat_stale(error):
        return False
    write_broker_health("unavailable", error=error, failure_count=_qmt_reconnect_count)
    log.error(
        "🛑 QMT内置桥接心跳已过期：账户尚不可验证；等待内置模型恢复。"
        "不因该错误重启客户端或daemon；外部进程存活不代表交易连接恢复。"
        "请核对客户端登录和A_SYSTEM_QMT_INNER运行状态；"
        "客户端退出/模型停止的触发原因尚需另查。原始错误：%s", error,
    )
    now_ts = time.time()
    since_ts = float(_qmt_inner_outage.setdefault("since_ts", now_ts))
    if now_ts - float(_qmt_inner_outage.get("diagnosed_ts") or 0.0) >= _QMT_CLIENT_DIAGNOSIS_INTERVAL_SEC:
        _qmt_inner_outage["diagnosis"] = _diagnose_qmt_client(log)
        _qmt_inner_outage["diagnosed_ts"] = now_ts
    diagnosis = _qmt_inner_outage.get("diagnosis") or {}
    if diagnosis.get("summary"):
        scene = f"{diagnosis['summary']}。{diagnosis['action']}"
    else:
        scene = "请核对客户端登录和A_SYSTEM_QMT_INNER运行状态。"
    minutes = (now_ts - since_ts) / 60.0
    span = f"已失联{minutes:.0f}分钟" if minutes >= 1 else "刚刚失联"
    if _notify_once_per(
        "qmt_inner_heartbeat_stale", 1800,
        "🛑 内置桥接失联，交易连接未恢复",
        f"内置模型心跳已过期（{span}），系统无法验证账户，交易调用继续阻断。{scene}"
        "系统不会因此自动退出或重启客户端。",
        level="timeSensitive",
    ):
        _qmt_inner_outage["alerted"] = True
    return True


def _notify_qmt_inner_outage_recovered(log: Any) -> bool:
    """账户重新可验证后，与🛑告警成对推送一次恢复；未推过告警则只清状态。

    必须在QMT锁外调用：推送走网络，不能占用唯一券商通道。
    """
    if not _qmt_inner_outage:
        return False
    alerted = bool(_qmt_inner_outage.get("alerted"))
    since_ts = float(_qmt_inner_outage.get("since_ts") or 0.0)
    _qmt_inner_outage.clear()
    if not alerted:
        return False
    minutes = max(0.0, (time.time() - since_ts) / 60.0) if since_ts else 0.0
    span = f"{minutes:.0f}分钟" if minutes >= 1 else "不到1分钟"
    log.info("内置桥接已恢复，失联%s，推送恢复通知。", span)
    return bool(
        _notify(
            "connection",
            "✅ 内置桥接已恢复，交易连接正常",
            f"内置模型心跳恢复，本次失联{span}，账户可验证，交易调用已放行。"
            "失联期间系统未发送任何委托。",
            level="timeSensitive",
        )
    )


def _qmt_connect_backoff_seconds(failure_streak: int) -> float:
    """连接失败的进程级退避；最长5分钟，成功后立即归零。"""

    schedule = (5.0, 15.0, 30.0, 60.0, 120.0, 300.0)
    index = min(max(int(failure_streak), 1), len(schedule)) - 1
    return schedule[index]


def _broker_config_with_qmt_override(
    broker_config: dict,
    *,
    qmt_path: str = "",
    session_id: str = "",
) -> dict:
    """按上次成功会话覆盖 QMT path/session，避免重复连接已知失败的默认 session。"""
    if not qmt_path and not session_id:
        return broker_config
    cfg = dict(broker_config)
    if qmt_path:
        os.environ[str(cfg.get("qmt_path_env", "QMT_PATH"))] = qmt_path
    if session_id:
        os.environ[str(cfg.get("session_id_env", "QMT_SESSION_ID"))] = str(session_id)
    return cfg


def _should_clear_qmt_cache_for_error(error_text: str) -> bool:
    """判断是否真的要清除 QMT 成功会话缓存。

    QMT 的 connect=-1 在实盘环境里可能是短暂忙，不一定代表 session 永久失效；
    日志里已经出现过同一 session 先 connect=-1、随后完整扫描又成功的情况。
    因此首选 session 单次失败不清缓存，完整扫描成功后会自然刷新缓存。
    只有缓存路径本身明显不可用时才清除。
    """
    text = str(error_text)
    hard_fail_markers = ["No such file", "不存在", "路径不存在", "not found"]
    return any(marker in text for marker in hard_fail_markers)


def _qmt_connect_once(
    broker_config: dict,
    *,
    preferred_only: bool,
    timeout_sec: float,
    qmt_path: str = "",
    session_id: str = "",
) -> Any:
    """在唯一QMT执行线程内同步建立连接。

    超时由外层BrokerExecutionService负责；若xtquant C++调用卡死，
    外层会标记通道中毒并终止整个daemon。这里不再创建一条无法
    回收的连接线程，避免超时后旧线程仍在抢QMT session。
    """
    del timeout_sec  # 仅保留参数兼容旧调用，真正超时在唯一执行通道。
    from src.qmt_broker_factory import create_qmt_adapter

    adapter = create_qmt_adapter(
        _broker_config_with_qmt_override(
            broker_config,
            qmt_path=qmt_path,
            session_id=session_id,
        )
    )
    adapter.connect(preferred_only=preferred_only)
    if hasattr(adapter, "assert_execution_ready"):
        adapter.assert_execution_ready()
    return adapter


def _qmt_connect(broker_config: dict, *, allow_full_scan: bool | None = None) -> Any:
    """建立新 QMT 连接。不持有 _qmt_lock，调用方按需加锁。

    连接原则：
    1. 启动门禁/关键重连使用 allow_full_scan=True，只做一次完整扫描。
       不先试缓存再叠加完整扫描，避免首选 session 超时线程未退出时又抢 QMT。
    2. 轻量心跳使用缓存优先，失败后交给下一轮关键重连处理。
    """
    global _qmt_connect_failure_streak
    global _qmt_connect_retry_not_before
    global _qmt_connect_last_error
    global _LAST_QMT_ERROR_TEXT

    monotonic_now = time.monotonic()
    if monotonic_now < _qmt_connect_retry_not_before:
        remaining = _qmt_connect_retry_not_before - monotonic_now
        raise QMTReconnectBackoffError(
            f"QMT建连统一退避中，{remaining:.1f}秒后才允许下一次真实连接；"
            f"上次错误={_qmt_connect_last_error or '未记录'}"
        )

    errors: list[str] = []
    cached = _load_qmt_last_success()
    attempts: list[dict[str, Any]] = []

    if allow_full_scan is True:
        # 一次完整扫描本身就会先试传入的缓存path/session，再遍历备用
        # session。旧实现先单独新建一个“缓存session”连接对象，失败后又
        # 新建第二个完整扫描对象；connect=-1时前一个对象的底层资源可能
        # 尚未释放，反而会干扰真正的备用session扫描。
        attempts.append({
            "label": "完整备用path/session",
            "preferred_only": False,
            "timeout_sec": 55.0,
            "qmt_path": str(cached.get("qmt_path", "")),
            "session_id": str(cached.get("session_id", "")),
        })
    elif cached:
        attempts.append({
            "label": "上次成功path/session",
            "preferred_only": True,
            "timeout_sec": 12.0,
            "qmt_path": str(cached.get("qmt_path", "")),
            "session_id": str(cached.get("session_id", "")),
        })
    else:
        attempts.append({
            "label": "完整备用path/session",
            "preferred_only": False,
            "timeout_sec": 25.0,
            "qmt_path": "",
            "session_id": "",
        })

    for attempt in attempts:
        try:
            adapter = _qmt_connect_once(
                broker_config,
                preferred_only=bool(attempt["preferred_only"]),
                timeout_sec=float(attempt["timeout_sec"]),
                qmt_path=str(attempt.get("qmt_path", "")),
                session_id=str(attempt.get("session_id", "")),
            )
            _save_qmt_last_success(
                qmt_path=str(getattr(adapter, "_active_qmt_path", "")),
                session_id=str(getattr(adapter, "_active_session_id", "")),
            )
            _qmt_connect_failure_streak = 0
            _qmt_connect_retry_not_before = 0.0
            _qmt_connect_last_error = ""
            return adapter
        except Exception as exc:
            errors.append(f"{attempt['label']}: {exc}")
            if attempt["label"] == "上次成功path/session" and _should_clear_qmt_cache_for_error(str(exc)):
                _clear_qmt_last_success(str(exc))
    error_text = "QMT连接失败: " + " | ".join(errors)
    _qmt_connect_failure_streak += 1
    _qmt_connect_last_error = error_text
    _LAST_QMT_ERROR_TEXT = error_text
    _qmt_connect_retry_not_before = (
        time.monotonic() + _qmt_connect_backoff_seconds(_qmt_connect_failure_streak)
    )
    raise RuntimeError(error_text)


def _get_qmt_execution_service() -> IntentBrokerExecutionService:
    global _qmt_execution_service
    with _qmt_execution_init_lock:
        if _qmt_execution_service is None:
            _qmt_execution_service = IntentBrokerExecutionService(
                intent_store=_trade_intent_store(),
                account_fingerprint_provider=_exit_account_fingerprint,
                business_date_provider=lambda: today_beijing().strftime("%Y%m%d"),
                # 建连在_qmt_get里单独给90秒；建连成功后的账户/委托/
                # 行情/下单均应在35秒内返回，否则线程已不可信。
                default_timeout=35.0,
                timeout_callback=_on_qmt_execution_timeout,
                recovery_required_callback=_on_broker_result_unknown,
                submit_event_callback=_on_submit_event,
            )
        return _qmt_execution_service


def _qmt_get_raw(broker_config: dict, *, allow_full_scan: bool | None = None) -> Any:
    """仅供唯一执行线程获取原始持久QMT连接。"""
    global _qmt_adapter
    if _qmt_adapter is None:
        effective_full_scan = allow_full_scan
        if effective_full_scan is None:
            # 2026-09-08事故：持久连接一次只读查询返回None后被释放，之后
            # 每轮都先试缓存session并失败；“第3轮完整扫描”在同轮第二次
            # 调用时又被刚设置的退避门拦截，导致完整扫描永远执行不到。
            # 在唯一建连入口按真实connect失败次数升级，第3次实际建连直接
            # 执行一次完整扫描，业务任务与账户心跳都无法绕过这条规则。
            effective_full_scan = _qmt_connect_failure_streak == 2
        _qmt_adapter = _qmt_connect(
            broker_config,
            allow_full_scan=bool(effective_full_scan),
        )
    return _qmt_adapter


def _qmt_get(broker_config: dict, *, allow_full_scan: bool | None = None) -> Any:
    """返回统一意图执行代理；业务线程永远拿不到原始QMT adapter。"""

    if _PROCESS_RECOVERY_EVENT.is_set():
        raise RuntimeError("进程级交易恢复已启动，拒绝继续访问QMT")
    service = _get_qmt_execution_service()
    if _qmt_adapter is None:
        service.call_function(
            lambda: _qmt_get_raw(
                broker_config,
                allow_full_scan=allow_full_scan,
            ),
            operation="connect_qmt",
            timeout=90.0,
        )
    return service.proxy(
        lambda: _qmt_get_raw(broker_config, allow_full_scan=allow_full_scan)
    )


_TRANSIENT_QMT_READ_ERROR_MARKERS = (
    "QMT账户查询返回None",
    "QMT账户查询返回空对象",
    "QMT持仓查询返回None",
    "QMT委托查询返回None",
    "QMT成交查询返回None",
    "QMT行情查询返回None",
)


def _is_transient_qmt_read_error(error: BaseException | str) -> bool:
    """只识别QMT明确的瞬时只读空返回，不放宽非法结构或账务矛盾。"""

    text = str(error)
    return any(marker in text for marker in _TRANSIENT_QMT_READ_ERROR_MARKERS)


def _qmt_query_account_positions(adapter: Any, *, timeout_sec: float = 25.0) -> tuple[Any, Any]:
    """账户连接验证：资产和持仓均必须经唯一QMT队列成功返回。

    账户在活动买单期间会出现 ``total_asset > available_cash + market_value``；
    先用QMT直接返回的frozen_cash认证。只有这一轮因“缺失策略持仓+
    资产差额”被拒绝时，才额外查一次当日委托，用非终态BUY的剩余金额
    解释冻结资金。不为每分钟心跳无条件增加QMT查询。
    """
    del timeout_sec  # 业务调用超时由执行服务统一管理，不再额外生成孤儿线程。
    for attempt_no in (1, 2):
        try:
            account = adapter.query_account()
            positions = adapter.query_positions()
            try:
                account = _sanitize_account_snapshot(
                    account,
                    positions,
                    log_inconsistent=False,
                )
            except BrokerSnapshotInconsistentError:
                # 资产和持仓查询本身已成功；只为识别活动买单冻结金额补查委托。
                active_orders = adapter.query_orders()
                account = _sanitize_account_snapshot(
                    account,
                    positions,
                    active_orders=active_orders,
                    log_inconsistent=True,
                )
            return account, positions
        except BrokerSnapshotInconsistentError:
            # 账务语义矛盾不是瞬时传输空返回，必须立即fail-closed。
            raise
        except BrokerPositionsUnknownError as exc:
            # 持仓列表空、账户却显示仍持有证券（适配器已重查）：查询通道正常，按快照不自洽处理，
            # 本轮不清仓、不买入，也不断开重连（2026-11-18）。
            raise BrokerSnapshotInconsistentError(str(exc)) from exc
        except Exception as exc:
            if attempt_no == 1 and _is_transient_qmt_read_error(exc):
                logger().warning(
                    "QMT只读查询瞬时空返回，保留当前持久连接并原会话复查1次：%s",
                    exc,
                )
                time.sleep(0.2)
                continue
            raise
    raise RuntimeError("QMT账户/持仓查询重试流程异常结束")


_ASSET_SANITY_ALERT_DAY = ""


class BrokerSnapshotInconsistentError(RuntimeError):
    """券商查询有返回，但同一组账户/持仓快照自相矛盾。"""


_ACTIVE_QMT_ORDER_STATUSES = ACTIVE_ORDER_STATUSES


def _active_buy_order_reserved_cash(active_orders: Any) -> float:
    """估算QMT当日活动买单尚未成交部分占用的资金。

    只认QMT明确的非终态状态和BUY/STOCK_BUY方向。字段缺失时返回0，
    不猜测、不用此函数放宽真实的持仓缺失。
    """

    from src.qmt_adapter import first_present, object_to_dict, to_float, to_int

    reserved = 0.0
    for raw_order in active_orders or []:
        data = object_to_dict(raw_order)
        status = to_int(
            first_present(data, ["order_status", "m_nOrderStatus", "status"], -1),
            -1,
        )
        if status not in _ACTIVE_QMT_ORDER_STATUSES:
            continue
        order_type = to_int(
            first_present(data, ["order_type", "m_nOrderType"], -1),
            -1,
        )
        side = str(
            first_present(data, ["side", "order_side", "direction"], "")
        ).strip().upper()
        if order_type != 23 and side not in {"BUY", "B", "买入"}:
            continue
        ordered = max(
            to_int(
                first_present(
                    data,
                    ["order_volume", "m_nOrderVolume", "volume", "quantity"],
                    0,
                )
            ),
            0,
        )
        traded = max(
            to_int(
                first_present(
                    data,
                    ["traded_volume", "m_nTradedVolume", "traded_qty", "deal_volume"],
                    0,
                )
            ),
            0,
        )
        price = max(
            to_float(
                first_present(
                    data,
                    ["price", "order_price", "m_dPrice", "limit_price"],
                    0.0,
                )
            ),
            0.0,
        )
        remaining = max(ordered - traded, 0)
        if remaining > 0 and price > 0:
            reserved += remaining * price
    return reserved


def _with_total_asset(account: Any, total: float) -> Any:
    """换掉总资产、返回新的一份账户快照（AccountSnapshot 只读，直接赋值会报错）。"""
    if dataclasses.is_dataclass(account):
        return dataclasses.replace(account, total_asset=total)
    account = copy.copy(account)
    account.total_asset = total
    return account


def _sanitize_account_snapshot(
    account: Any,
    positions: Any,
    *,
    active_orders: Any = None,
    log_inconsistent: bool = True,
) -> Any:
    """总资产自洽性校验（2026-07-25 事故：非交易日QMT先返回0、后返回1亿）；返回校验后的账户，调用方必须用返回值。

    QMT 偶发返回脏的 total_asset，而它直接决定单票/总仓位上限：
      - total_asset=0   → 仓位上限=0 → 当日买入全部被拒（漏开仓）；
      - total_asset=1亿 → 误触发容量墙里程碑，且7.30取消单笔硬顶后会超买。
    校验用两个独立字段交叉验证：total_asset ≈ available_cash + Σ持仓市值。
    偏离一倍以上判定脏读，改用 implied 值（可信度更高：由两个独立字段算出），
    并推送告警。implied 也不可用时保持原值不动，交由上层风控/人工处理。
    """
    global _ASSET_SANITY_ALERT_DAY
    try:
        total = float(getattr(account, "total_asset", 0.0) or 0.0)
        cash = float(getattr(account, "available_cash", 0.0) or 0.0)
        mv = 0.0
        broker_aliases: set[str] = set()
        for p in (positions or []):
            try:
                volume = max(int(getattr(p, "volume", 0) or 0), 0)
                if volume <= 0:
                    continue
                mv += float(getattr(p, "market_value", 0.0) or 0.0)
                broker_aliases.update(_ts_code_aliases(getattr(p, "ts_code", "")))
            except (TypeError, ValueError):
                continue
        base_implied = cash + mv
        reported_frozen = max(
            float(getattr(account, "frozen_cash", 0.0) or 0.0),
            0.0,
        )
        order_reserved = _active_buy_order_reserved_cash(active_orders)
        # 冻结金额只能解释 total 中已经存在的正差额，不能反向把过期/
        # 延迟委托金额加到账户总资产上。如此既兼容QMT frozen_cash字段缺失，
        # 又不会用委托表掩盖 total_asset=0 等脏读。
        positive_gap = max(total - base_implied, 0.0)
        recognized_reserved = min(
            max(reported_frozen, order_reserved),
            positive_gap,
        )
        implied = base_implied + recognized_reserved

        # 2026-08-18事故：QMT在08:06/08:07连续两轮瞬时返回空持仓，
        # 但total_asset仍比cash多出整仓市值。旧逻辑错把total_asset改小，
        # 随后又把真实策略仓当幽灵仓清掉。如今只要本地有活跃/近期误清策略身份，
        # 券商快照缺该票，且资产差额又证明“持仓列表可能不完整”，整组快照直接作废。
        expected_aliases = _strategy_identity_aliases(include_recent_ghost=True)
        missing_aliases = expected_aliases - broker_aliases
        unexplained_asset = total - implied
        if missing_aliases and (
            (total <= 0 and implied <= 0)
            or unexplained_asset > max(abs(total) * 0.05, 1_000.0)
        ):
            missing_codes = sorted(
                {
                    alias.split(".")[0]
                    for alias in missing_aliases
                    if alias and alias.split(".")[0].isdigit()
                }
            )
            raise BrokerSnapshotInconsistentError(
                "QMT持仓快照与策略账本/资产不自洽："
                f"缺失策略代码={missing_codes or sorted(missing_aliases)} "
                f"总资产={total:.2f} 可用资金={cash:.2f} 已返回持仓市值={mv:.2f} "
                f"认证冻结资金={recognized_reserved:.2f} "
                f"未解释差额={unexplained_asset:.2f}。"
                "本轮禁止清理本地持仓或执行新买入。"
            )
        if implied <= 0:
            return account   # 两个字段都不可用，无从校正，保持原值
        # 容差：total 落在 implied 的 [0.5, 2] 倍内视为正常（含日内浮盈亏/冻结资金差异）
        if 0.5 * implied <= total <= 2.0 * implied:
            return account
        today = today_beijing().strftime("%Y%m%d")
        corrected = total < implied
        action_text = (
            f"已改用{implied / 10000:.2f}万"
            if corrected
            else "保留券商total_asset，不用较小的cash+mv反向改写"
        )
        logger().error(
            "⚠️ [账户资产脏读] QMT返回总资产%.2f万，与可用资金%.2f万+"
            "持仓市值%.2f万+认证冻结%.2f万=%.2f万严重不符；%s。",
            total / 10000,
            cash / 10000,
            mv / 10000,
            recognized_reserved / 10000,
            implied / 10000,
            action_text,
        )
        # 持仓市值已返回、但total_asset短暂为0时，可以用cash+mv保守修正。
        # 反向的total>cash+mv可能是冻结资金或持仓列表不完整，绝不再擅自把总资产改小。
        # 2026-12-23 前这里直接给只读快照赋值，报错后静默返回：12-04 23:23 总资产读成0，既没改用重算的数也没推送。
        if corrected:
            account = _with_total_asset(account, implied)
        if _ASSET_SANITY_ALERT_DAY != today:
            _ASSET_SANITY_ALERT_DAY = today
            _notify(
                "system_error", "⚠️ 账户资产快照不自洽",
                f"QMT返回总资产{total / 10000:.2f}万，与可用{cash / 10000:.2f}万+"
                f"市值{mv / 10000:.2f}万+认证冻结{recognized_reserved / 10000:.2f}万"
                f"={implied / 10000:.2f}万不符，{action_text}。若持续出现请检查QMT终端。",
                level="timeSensitive",
            )
    except BrokerSnapshotInconsistentError as exc:
        # 必须传递给心跳/业务调用者：本轮只记录失败并下轮重试，
        # 不允许继续把矛盾快照当成空仓、清账或放行新买入。
        if log_inconsistent:
            logger().error("❌ 券商快照无效：%s", exc)
        raise
    except Exception as exc:  # noqa: BLE001
        logger().warning("账户资产自洽性校验异常（不影响主流程）：%s", exc)
    return account


_LAST_QMT_ERROR_TEXT = ""
# 套接字资源耗尽时的退出码（2026-07-27 事故）。注意：daemon 由 start_windows.py 以
# DETACHED_PROCESS 启动，keeper 拿不到本退出码——它只按"进程不在就拉起"工作，行为一致。
# 本退出码用于人工排查（事件查看器/手动前台运行时可见），以及未来若改为非 detached 启动。
EXIT_CODE_SOCKET_EXHAUSTED = 87
EXIT_CODE_QMT_CHANNEL_POISONED = 88
EXIT_CODE_BROKER_RESULT_UNKNOWN = 91
EXIT_CODE_QMT_RECONNECT_STALLED = 92


def _on_qmt_execution_timeout(reason: str, sequence: int) -> None:
    """QMT C++调用无法安全中断时，用进程重启回收整条通道。"""

    message = f"QMT唯一执行通道超时中毒：{reason} sequence={sequence}"
    _request_process_recovery(
        reason=message,
        exit_code=EXIT_CODE_QMT_CHANNEL_POISONED,
        heartbeat_status="qmt_channel_poisoned_restarting",
        title="🔄 QMT执行通道卡死，自动重启中",
        body=(
            f"{reason}。未知结果委托不会盲目重发；keeper拉起新进程后会先用"
            "QMT持仓、委托和成交恢复，再启动交易线程。"
        ),
        clear_qmt_cache=True,
    )


def _on_broker_result_unknown(reason: str, sequence: int) -> None:
    """下单/撤单调用异常且结果未知时，立即切换到券商事实恢复。"""

    message = f"券商交易动作结果未知：{reason} sequence={sequence}"
    _request_process_recovery(
        reason=message,
        exit_code=EXIT_CODE_BROKER_RESULT_UNKNOWN,
        heartbeat_status="broker_result_recovery_restarting",
        title="🔄 券商交易结果未知，程序自动恢复",
        body=(
            f"{reason}。系统不会盲目重发；keeper拉起新进程后会先核对QMT"
            "委托、成交、持仓和事务意图，再恢复开平仓线程。"
        ),
        clear_qmt_cache=True,
    )



def _on_submit_event(event: str, info: dict[str, Any]) -> None:
    """下单入口的重试结果（2026-12-03 用户要求）：今日放弃、结果未知、掉线或没回应后重发成功，都推送。

    同一策略、同一股票、同一方向10分钟内只推一次，长时间掉线时开盘后补仓每一片都放弃也不会刷屏。"""

    leg = str(info.get("strategy_leg", "") or "")
    code = str(info.get("ts_code", "") or "")
    name = str(info.get("name", "") or "")
    side = "买入" if str(info.get("side", "")).upper() == "BUY" else "卖出"
    channel = str(info.get("channel", "") or "")
    what = f"策略={leg} {code} {name} {side}{int(info.get('quantity', 0) or 0)}股" + (f"（{channel}）" if channel else "")
    reason = str(info.get("reason", "") or "")
    deadline = str(info.get("deadline", "") or "")
    if event == "gave_up" and side == "卖出":
        # 卖出不按“当天放弃”（2026-12-03 用户决定）：放弃的只是这一笔。
        title = f"⚠️ {leg}卖出这一笔没发出去，稍后补挂"
        body = (f"{what}：{reason}" + (f"（这一笔有效时间到{deadline}）" if deadline else "")
                + "。这一笔放弃；平仓看门狗和后面的卖出步骤会按同样规则补挂，今天卖不掉的明天开盘接着卖。")
        logger().error("⚠️ [卖出这一笔放弃] %s：%s", what, reason)
    elif event == "gave_up":
        title = f"⚠️ {leg}{side}没发出去，本笔今日取消"
        body = (f"{what}：{reason}。本笔今日取消、不再重发" + (f"（有效时间到{deadline}）" if deadline else "")
                + "；策略后面的步骤照原规则继续（如开盘前预挂、开盘后补仓）。")
        logger().error("⚠️ [下单放弃] %s：%s", what, reason)
    elif event == "unknown":
        title = f"⚠️ {leg}{side}结果未知，后台核实中"
        body = (f"{what}：{reason}。" + ("核实前同策略不再买入，" if side == "买入" else
                "平仓核算按券商真实委托算，不会重复卖，")
                + "后台每30秒查一次券商当日委托：查到就按真实委托记账，券商在线、连续两轮查不到就认定没送达，都会再推送。")
        logger().error("⚠️ [下单结果未知] %s：%s", what, reason)
    elif event == "sent_after_retry":
        title = f"✅ {leg}{side}重发成功"
        body = f"{what}：券商掉线或没回应后重发，已被券商受理（委托在券商可查到）。"
        logger().warning("✅ [下单重发成功] %s", what)
    else:
        return
    _notify_once_per(f"submit_event:{event}:{leg}:{code}:{side}", 600, title, body, level="timeSensitive")

# 快照不通过的推送（2026-11-18 用户要求优化）：QMT 偶尔返回空持仓列表（当天5段，最长15:17~15:23约7分钟，
# 都自己恢复），以前每段都推一次。改为连续不通过满10分钟才推（写明持续多久和原因），之后每30分钟最多
# 再推一次，推过的恢复时再推一条；每轮“不清仓、不买入、不重连”的保护和日志不变。收盘前读不到持仓另由
# 平仓看门狗14:59电话报警（src/daemon/close.py）。
SNAPSHOT_ALERT_AFTER_SEC = 600.0
SNAPSHOT_REALERT_SEC = 1800.0
_snapshot_bad_since: float | None = None    # 这一段不通过开始的 time.monotonic()
_snapshot_last_alert: float | None = None   # 这一段最近一次推送的 time.monotonic()


def _record_broker_snapshot_inconsistent(
    error: BrokerSnapshotInconsistentError,
    log: Any,
    *,
    context: str,
) -> None:
    """记录业务快照不一致，但绝不重建QMT连接。

    账户、持仓（以及必要时的委托）查询已经有返回，证明传输通道可用。
    这类错误必须fail-closed阻断本轮派生交易，但若把它当成掉线反复
    connect，会主动销毁仍正常的持久会话并耗尽xtquant资源。
    """

    global _snapshot_bad_since, _snapshot_last_alert
    write_broker_health(
        "snapshot_inconsistent",
        error=error,
        failure_count=0,
    )
    log.error(
        "⛔ QMT查询通道仍可用，但券商快照未通过账务认证（%s）：%s。"
        "本轮禁止持仓清理和新买入，保留原QMT会话，不执行断连/重连。",
        context,
        error,
    )
    now = time.monotonic()
    if _snapshot_bad_since is None:
        _snapshot_bad_since = now
    lasted = now - _snapshot_bad_since
    if lasted < SNAPSHOT_ALERT_AFTER_SEC:
        return
    if _snapshot_last_alert is not None and now - _snapshot_last_alert < SNAPSHOT_REALERT_SEC:
        return
    if _notify(
        "system_error",
        "⚠️ 账户快照校验持续未通过",
        f"已连续{lasted / 60:.0f}分钟：{str(error).split('。')[0][:200]}。"
        "系统一直拒绝持仓清理和新买入（QMT连接正常，不重连）；"
        "请看QMT持仓页的持仓和活动委托是否正常，恢复后会再通知。",
        level="timeSensitive",
    ):
        _snapshot_last_alert = now


def _note_broker_snapshot_ok(log: Any) -> None:
    """账户心跳通过：结束一段快照不通过；推过提醒的，再推一条恢复。"""

    global _snapshot_bad_since, _snapshot_last_alert
    if _snapshot_bad_since is None:
        return
    lasted = time.monotonic() - _snapshot_bad_since
    alerted = _snapshot_last_alert is not None
    _snapshot_bad_since = None
    _snapshot_last_alert = None
    log.info("✅ 账户快照校验恢复通过：不通过持续%.0f秒%s。", lasted, "（已推送提醒）" if alerted else "（不到推送门槛）")
    if alerted:
        _notify(
            "system_error",
            "✅ 账户快照已恢复",
            f"连续{lasted / 60:.0f}分钟不通过后恢复，持仓清理和新买入恢复正常。",
            level="active",
        )


def _request_qmt_resource_recovery(error: BaseException) -> bool:
    """xtquant连接器/套接字已耗尽时，只允许整进程回收一次。"""

    error_text = str(error)
    if not _is_socket_resource_exhausted(error_text):
        return False
    return _request_process_recovery(
        reason=f"QMT底层连接资源已耗尽:{error_text}",
        exit_code=EXIT_CODE_SOCKET_EXHAUSTED,
        heartbeat_status="qmt_resources_exhausted_restarting",
        title="🔄 QMT资源耗尽，程序自动恢复",
        body=(
            "xtquant已报WaitingFreeWriter/套接字资源耗尽。"
            "daemon已熔断新建会话并退出，keeper将启动全新进程；"
            "新进程会先核对真实委托、成交和持仓，不会盲目重发。"
        ),
        clear_qmt_cache=False,
    )


def _request_qmt_reconnect_stalled_recovery(error: BaseException) -> bool:
    """旧miniQMT多次建连失败时只回收daemon，绝不重启客户端。"""

    # 内置模型属于客户端进程；重启daemon不能恢复其心跳。包括统一退避
    # 包装中的同一错误都应保持原进程等待，不能误用miniQMT资源回收路径。
    if _is_qmt_inner_heartbeat_stale(error):
        return False

    if _qmt_connect_failure_streak < 3:
        return False
    error_text = str(error)
    if "connect=-1" not in error_text and "QMT连接失败" not in error_text:
        return False
    return _request_process_recovery(
        reason=(
            "QMT持久连接丢失且本进程连续建连失败，完整备用session扫描仍未恢复:"
            f"{error_text}"
        ),
        exit_code=EXIT_CODE_QMT_RECONNECT_STALLED,
        heartbeat_status="qmt_reconnect_stalled_restarting",
        title="🔄 QMT重连卡死，程序自动恢复",
        body=(
            "QMT持久连接丢失后，当前daemon的首选及备用session均未恢复。"
            "系统已停止继续交易并退出当前进程；keeper拉起全新进程后会先核对"
            "真实委托、成交和持仓，再恢复调度，禁止盲目重发。"
        ),
        clear_qmt_cache=False,
    )


def _qmt_reset() -> None:
    """通过唯一执行线程断开并清除持久连接。"""

    service = _get_qmt_execution_service()
    service.call_function(_qmt_reset_raw, operation="reset_qmt_connection", timeout=30)


def _qmt_reset_raw() -> None:
    """只允许唯一执行线程调用的原始连接清理。"""
    global _qmt_adapter
    if _qmt_adapter is not None:
        try:
            _qmt_adapter.disconnect()
        except Exception:
            pass  # 可以忽略：断线时断开连接常会失败，连接对象随后丢弃重建
        _qmt_adapter = None


CAPACITY_WALL_STATE = PROJECT_ROOT / "data" / "state" / "capacity_wall_milestone.json"


def _check_capacity_wall_milestone(total_asset: float, config: dict, log: Any) -> None:
    """容量墙里程碑提醒：70%目标仓位下账户总资产约达到2000万时推送。

    背景:历史两年全链重放(docs/capital_roadmap_2026.md)的80%口径阈值为1750万，对应单笔1400万容量；
    2026-12-25单票封顶改为70%后，达到同一1400万约需2000万，之后容量渐进摊薄。
    达标时提醒用户启动扩容研究：
    用届时积累的实盘逐片执行数据,扩大票域开发大容量新腿。
    每周最多提醒一次,直到用户处理(关闭=config.live_trade.capacity_wall_alert_enabled=false)。
    """
    try:
        lt = config.get("live_trade", {})
        if not bool(lt.get("capacity_wall_alert_enabled", True)):
            return
        threshold = float(lt.get("capacity_wall_alert_threshold", 20_000_000))
        if total_asset < threshold:
            return
        today_s = today_beijing().strftime("%Y%m%d")
        state = {}
        if CAPACITY_WALL_STATE.exists():
            state = json.loads(CAPACITY_WALL_STATE.read_text(encoding="utf-8"))
        last = str(state.get("last_alert", ""))
        if last and (datetime.datetime.strptime(today_s, "%Y%m%d")
                     - datetime.datetime.strptime(last, "%Y%m%d")).days < 7:
            return
        mkdir_p(CAPACITY_WALL_STATE.parent)
        CAPACITY_WALL_STATE.write_text(
            json.dumps({"last_alert": today_s, "total_asset": total_asset}), encoding="utf-8")
        log.warning("🏁 [容量墙里程碑] 总资产%.0f万 ≥ %.0f万,当前策略进入容量摊薄区,推送提醒。",
                    total_asset / 1e4, threshold / 1e4)
        _notify("system_error", "🏁 里程碑:账户达到当前容量墙",
                f"总资产{total_asset / 1e4:.0f}万。当前小票策略池的满速复利区已跑完"
                f"({ACE_FULL_TARGET_PCT:.0%}目标仓位开始超过中位票2%容量),此后每笔收益率将随资金增长摊薄"
                f"(渐近线约1亿,见docs/capital_roadmap_2026.md)。是时候启动新阶段研究:"
                f"用这段时间积累的实盘逐片执行数据,研究容量墙之后的扩容策略"
                f"(扩大票域/大容量新腿)。请找Claude开工。",
                level="timeSensitive")
    except Exception as e:
        log.warning("容量墙里程碑检查异常(不影响交易):%s", e)


def _strategy_only_market_value(
    broker_positions: Any,
    *,
    exclude_due_today: bool = False,
    as_of_date: str = "",
    family: str | None = None,
    occupying: bool | None = None,
) -> float:
    """QMT持仓中仅属于本策略系统的市值(2026-07-17 用户拍板:打新中签的
    债券/股票、人工买入等一切非策略持仓,不进入交易系统逻辑)。

    识别规则:QMT持仓代码能匹配本地策略持仓(open/sell_pending)=策略仓;
    其余(申购中签/人工/理财)=外部持仓,不计入仓位口径,防止其市值挤占
    total_position_cap 的策略额度。本地持仓文件只由策略成交写入(record_buy),
    因此"在本地"是策略身份的唯一判据，覆盖 A/C/M/L，并保留历史持仓（含退役的E、D）的身份识别。

    occupying：True=只计仍占名额的仓，False=只计停牌锁住、不占名额的旧仓，按 as_of_date（默认当天）判断；None=全部。
    exclude_due_today 仅为兼容旧调用签名保留，现已不再排除到期仓。
    新口径要求旧策略仓实际清空前禁止新开仓，因此今日到期、逾期、sell_pending
    与普通未到期仓都必须计入策略市值。
    """
    # 近期被自动幽灵清理误关、但券商又返回的持仓仍属于策略仓。
    # 在恢复写盘完成前也要计入市值，不允许短暂降级成外部仓而腾出仓位。
    # family="ACE"/"M" 只计对应策略族（ACE与M资金分开计算仓位上限）。
    local_aliases = _strategy_identity_aliases(
        include_recent_ghost=True, family=family, occupying=occupying, slot_day=as_of_date)
    total = 0.0
    for p in (broker_positions or []):
        if int(getattr(p, "volume", 0) or 0) <= 0:
            continue
        if any(al in local_aliases for al in _ts_code_aliases(getattr(p, "ts_code", ""))):
            total += float(getattr(p, "market_value", 0.0) or 0.0)
    return total


def _non_ace_market_value(broker_positions: Any, day: str = "") -> float:
    """与 ACE 当日开仓分开的并行占用：M，ACE+M+L 新框架再加 L（2026-11-26），再加停牌锁住、不占名额的 ACE 旧仓
    （2026-12-25）。ACE 开仓上限按 99.5% 减去它。没有 L 仓和停牌旧仓时，返回值就是 M 市值本身。
    """
    return (_strategy_only_market_value(broker_positions, family=M_LEG)
            + _strategy_only_market_value(broker_positions, family=L_LEG)
            + _strategy_only_market_value(broker_positions, family="ACE", occupying=False, as_of_date=day))


def _broker_has_strategy_position(broker_positions: Any) -> bool:
    """券商持仓中是否有匹配本地策略持仓(positions.json)的票。

    2026-07-23 用户重申:打新中签的债券/股票、人工买入等外部持仓,绝不占用
    交易逻辑。_last_account_has_position 原从券商全部持仓(含转债)设,会让
    "账户只剩一个打新转债"被误判为"有持仓"→影响轮询/盯盘判定。改用策略口径:
    仅当券商持有能匹配本地 open/sell_pending 记录的票才算 True。
    """
    local_aliases = _strategy_identity_aliases(include_recent_ghost=True)
    if not local_aliases:
        return False
    for p in (broker_positions or []):
        if int(getattr(p, "volume", 0) or 0) <= 0:
            continue
        if any(al in local_aliases for al in _ts_code_aliases(getattr(p, "ts_code", ""))):
            return True
    return False


def _broker_has_preexisting_strategy_position(
    broker_positions: Any,
    as_of_date: str = "",
    family: str | None = "ACE",
    *,
    include_locked: bool = False,
) -> bool:
    """券商是否仍实际持有“本次开仓日前已存在”、并且还占着名额的系统策略仓。

    停牌锁住的旧仓不再占名额（见 _slot_released）；include_locked=True 时照样算进来，给“有任何旧仓都不行”的同日分仓用。

    本地 open/sell_pending 记录提供策略身份，券商 volume>0 提供实际持仓事实；
    两者必须同时匹配才阻断，因此打新中签、债券和人工仓不会误触发。
    buy_date 等于检查日的记录是当日本次集合竞价/POV部分成交，允许继续完成同一笔；
    buy_date 早于检查日或缺失的记录都视为旧仓，含今日到期、逾期和待卖状态。
    """
    check_date = as_of_date or today_beijing().strftime("%Y%m%d")
    # 最终买入门禁不能只信status=open。若QMT瞬时空快照曾将真实仓误标closed，
    # 近期自动误清记录仍是策略身份证据；只要券商又返回该票，就必须阻断新仓。
    # 2026-11-12 ACE+M：ACE的串行单仓门禁只看ACE旧仓，M持仓不阻断ACE；
    # M自己的门禁传 family="M"。
    preexisting_aliases = _strategy_identity_aliases(
        include_recent_ghost=True,
        preexisting_on=check_date,
        family=family,
        occupying=None if include_locked else True,
    )
    if not preexisting_aliases:
        return False
    return any(
        int(getattr(position, "volume", 0) or 0) > 0
        and any(
            alias in preexisting_aliases
            for alias in _ts_code_aliases(getattr(position, "ts_code", ""))
        )
        for position in (broker_positions or [])
    )


def _account_status_pre_close_map(
    ts_codes: list[str],
    as_of_date: datetime.date | None = None,
) -> dict[str, float]:
    """从本地日线取得昨收，只用于账户状态展示。

    账户心跳的连接结论只能来自账户与持仓查询。旧实现为了展示“今日涨跌幅”，
    每轮又调用一次同步 ``get_full_tick``；该非必要行情调用一旦卡住，会污染唯一
    QMT执行通道并触发daemon重启。这里改读收盘流水线已有的日线文件：当日文件
    已落地时读取 ``pre_close``，盘中尚无当日文件时读取上一交易日 ``close``。
    文件缺失或格式异常只省略今日涨跌幅，不影响账户验证、风控或交易任务。
    """
    requested = {str(code).strip().upper() for code in ts_codes if str(code).strip()}
    if not requested:
        return {}

    trade_date = as_of_date or today_beijing()
    daily_dir = PROJECT_ROOT / "data" / "raw" / "daily"
    current_path = daily_dir / f"{trade_date:%Y%m%d}.csv"
    if current_path.exists():
        source_path = current_path
        price_column = "pre_close"
    else:
        previous_date = prev_n_trade_days(trade_date, 1)
        source_path = daily_dir / f"{previous_date:%Y%m%d}.csv"
        price_column = "close"

    try:
        mtime_ns = source_path.stat().st_mtime_ns
        cache_hit = (
            _ACCOUNT_STATUS_DAILY_CACHE.get("path") == str(source_path)
            and _ACCOUNT_STATUS_DAILY_CACHE.get("mtime_ns") == mtime_ns
            and _ACCOUNT_STATUS_DAILY_CACHE.get("price_column") == price_column
        )
        if cache_hit:
            all_prices = dict(_ACCOUNT_STATUS_DAILY_CACHE.get("prices") or {})
        else:
            all_prices: dict[str, float] = {}
            with source_path.open("r", encoding="utf-8-sig", newline="") as file:
                for row in csv.DictReader(file):
                    code = str(row.get("ts_code", "")).strip().upper()
                    if not code:
                        continue
                    try:
                        price = float(row.get(price_column, 0.0) or 0.0)
                    except (TypeError, ValueError):
                        continue
                    if price > 0:
                        all_prices[code] = price
            _ACCOUNT_STATUS_DAILY_CACHE.update(
                {
                    "path": str(source_path),
                    "mtime_ns": mtime_ns,
                    "price_column": price_column,
                    "prices": all_prices,
                }
            )
        return {code: all_prices[code] for code in requested if code in all_prices}
    except (OSError, csv.Error):
        return {}


# 每日账户记录（2026-11-18，实盘开仓平仓记录的一部分）：每个交易日收盘后记一行，QMT重启保留，并导出到虚拟机，
# QMT外检查把它并进同步目录 data/live_trades/（src/live_trade_ledger.py），用来算实盘账户的收益曲线和回撤。
ACCOUNT_DAILY_PATH = PROJECT_ROOT / "reports" / "execution_tracking" / "account_daily.csv"
ACCOUNT_DAILY_FIELDS = ("date", "recorded_at", "total_asset", "available_cash", "ace_market_value", "m_market_value",
                        "other_market_value", "position_count")
ACCOUNT_DAILY_AFTER = datetime.time(15, 5)
_account_daily_done = ""


# 开仓定仓前的总资产核对（2026-12-23起）：仓位按总资产算，券商偶尔会返回不对的数（12-22 晚上返回过 8.19 万，实际 19.76 万；
# 12-04 晚上返回过 0，实际 18.34 万）。持仓最多 99.5%、最大涨跌 30%，正常隔夜变化到不了 35%；超过多半是读数错误，或当天有大额出入金。
SIZING_EQUITY_MAX_CHANGE = 0.35
SIZING_EQUITY_RECORD_MAX_AGE_DAYS = 15      # 比春节、国庆假期长，太旧的记录不用来比
_sizing_equity_alerts: set[tuple[str, str]] = set()     # （日期, 哪种情况）：每种情况一天只推一次


def _last_close_equity(today_str: str) -> tuple[str, float]:
    """最近一个交易日收盘后记下的（日期, 总资产）；没有、读不了或太旧时返回 ("", 0.0)。"""
    try:
        with ACCOUNT_DAILY_PATH.open("r", encoding="utf-8-sig", newline="") as handle:
            rows = [(str(r.get("date", "")), float(r.get("total_asset") or 0.0)) for r in csv.DictReader(handle)]
        day, equity = max(row for row in rows if row[0] < today_str)
        age = (datetime.datetime.strptime(today_str, "%Y%m%d") - datetime.datetime.strptime(day, "%Y%m%d")).days
        if math.isfinite(equity) and equity > 0 and age <= SIZING_EQUITY_RECORD_MAX_AGE_DAYS:
            return day, equity
    except (OSError, ValueError, TypeError):
        logger().info("没有可用的收盘账户记录，本次定仓不做总资产核对。")
    return "", 0.0


def _money(value: Any) -> float:
    """金额字段转数字；空、负数、非有限数一律当0。"""
    try:
        number = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) and number > 0 else 0.0


def guard_sizing_equity(account: Any, positions: Any, today_str: str) -> Any:
    """定仓前调用（账户、持仓在同一把锁里先后取）：总资产和最近收盘记录差35%以上、或读成0时，不直接拿来定仓。

    - 多35%以上：按收盘记录定仓（宁可少买）。
    - 少35%以上或为0：改用“可用资金＋冻结资金＋全部持仓市值”重算（平时和总资产最多差0.55%，2026-11-18~12-23 实盘26天）。
      重算的数和收盘记录对得上（±35%内）就用它，但不超过收盘记录；对不上时，总资产大于0照用较小的数，为0用可用资金＋持仓市值，
      同样不超过收盘记录。
    - 没有收盘记录可以核对时不改数：读成0就开不了仓（额度算成0），和以前一样。
    """
    total = _money(getattr(account, "total_asset", 0.0))
    day, last = _last_close_equity(today_str)

    def near(value: float) -> bool:
        return last > 0 and abs(value / last - 1.0) <= SIZING_EQUITY_MAX_CHANGE

    if total > 0 and (not last or near(total)):
        return account
    base = _money(getattr(account, "available_cash", 0.0)) + sum(
        _money(getattr(p, "market_value", 0.0)) for p in positions or [])
    rebuilt = base + _money(getattr(account, "frozen_cash", 0.0))
    record = "%s收盘是%.2f万" % (day, last / 1e4) if last else "没有最近的收盘记录可比"
    if last and total > last:
        kind, equity = "偏高", last
        action = "今天开仓按收盘记录算仓位。如果是你当天入金，属于正常，收盘后自动恢复；不是的话请告诉 Claude。"
    elif near(rebuilt):
        kind, equity = "已重算", min(rebuilt, last)
        action = "可用资金、冻结资金加持仓市值是%.2f万，和收盘记录对得上，今天开仓改按%.2f万算仓位，不用处理。" % (
            rebuilt / 1e4, equity / 1e4)
    elif total > 0:
        kind, equity = "偏低", total
        action = "可用资金、冻结资金加持仓市值是%.2f万，也和收盘记录对不上，今天开仓按较小的数算，可能买得偏少。" % (rebuilt / 1e4)
        action += "如果是你当天出金，属于正常；不是的话请告诉 Claude。"
    elif base > 0 and last:
        kind, equity = "读成0", min(base, last)
        action = "今天开仓改按可用资金加持仓市值%.2f万算仓位，请告诉 Claude 核对。" % (equity / 1e4)
    else:
        kind, equity = "开不了仓", 0.0
        action = ("可用资金加持仓市值是%.2f万，没法核对对不对，" % (base / 1e4) if base > 0 else "可用资金和持仓也读不到，") + (
            "暂时开不了仓。请看一眼QMT是否登录正常，再告诉 Claude。")
    detail = "券商返回总资产%.2f万，%s；%s" % (total / 1e4, record, action)
    logger().error("⚠️ [定仓核对] %s", detail)
    if (today_str, kind) not in _sizing_equity_alerts:
        _sizing_equity_alerts.add((today_str, kind))
        _notify_async("system_error", "⚠️ 开仓前总资产读数不对", detail, level="timeSensitive")
    return account if equity == getattr(account, "total_asset", None) else _with_total_asset(account, equity)


def _framework_is_ace_m_l() -> bool:
    from src.daemon.plans import framework_from_config
    from src.portfolio_ace_m import FRAMEWORK_ACE_M_L

    return framework_from_config() == FRAMEWORK_ACE_M_L


def _record_account_daily(account: Any, live_positions: list[Any]) -> None:
    """收盘后第一次账户心跳记一行当天账户（一天只记一次）；失败只记警告，不影响心跳和交易。"""
    global _account_daily_done
    now = now_beijing()
    day = now.strftime("%Y%m%d")
    if _account_daily_done == day or now.time() < ACCOUNT_DAILY_AFTER or not is_trade_day(now.date()):
        return
    try:
        rows = []
        if ACCOUNT_DAILY_PATH.exists():
            with ACCOUNT_DAILY_PATH.open("r", encoding="utf-8-sig", newline="") as handle:
                rows = list(csv.DictReader(handle))
        if not any(str(row.get("date", "")) == day for row in rows):
            ace = _strategy_only_market_value(live_positions, family="ACE")
            m_value = _strategy_only_market_value(live_positions, family=M_LEG)
            l_value = _strategy_only_market_value(live_positions, family=L_LEG)
            total_mv = sum(float(getattr(p, "market_value", 0.0) or 0.0) for p in live_positions)
            # ACE+M+L（2026-11-26）：新框架另记一列L市值（不再算进“其它”）；现行框架没有L仓，文件格式与原来相同
            fields = ACCOUNT_DAILY_FIELDS
            if l_value or any("l_market_value" in row for row in rows) or _framework_is_ace_m_l():
                fields = ACCOUNT_DAILY_FIELDS + ("l_market_value",)
            record = {
                "date": day, "recorded_at": now.strftime("%Y-%m-%d %H:%M:%S"),
                "total_asset": round(float(getattr(account, "total_asset", 0.0) or 0.0), 2),
                "available_cash": round(float(getattr(account, "available_cash", 0.0) or 0.0), 2),
                "ace_market_value": round(ace, 2), "m_market_value": round(m_value, 2),
                "other_market_value": round(max(total_mv - ace - m_value - l_value, 0.0), 2),
                "position_count": len(live_positions),
            }
            if "l_market_value" in fields:
                record["l_market_value"] = round(l_value, 2)
            rows.append(record)
            mkdir_p(ACCOUNT_DAILY_PATH.parent)
            tmp = ACCOUNT_DAILY_PATH.with_name(ACCOUNT_DAILY_PATH.name + ".tmp")
            with tmp.open("w", encoding="utf-8-sig", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=fields)
                writer.writeheader()
                writer.writerows(rows)
            os.replace(tmp, ACCOUNT_DAILY_PATH)
        _account_daily_done = day
    except Exception as exc:  # noqa: BLE001
        logger().warning("记录当日账户失败（不影响交易，下次心跳重试）：%s", exc)


def _print_account_status_report(log, live_positions, masked_acct, positions, now_str, config, total_asset, pre_close_map):
    """账户心跳的持仓部分：逐票同步券商持仓、按票合并分片成本、算收益并推送亏损告警，打印账户和持仓（从 _print_account_status 拆出，语句原样）。"""
    if live_positions:
        # 逐票同步(2026-07-23):账户非空(如有打新中签转债)时,原全账户清理不触发,
        # 手动卖出的策略持仓会成永久幽灵仓卡住开仓。此处逐票核对券商实际持仓,
        # 连续N次查无的本地持仓自动标 closed(query_positions 已成功,可安全核对)。
        try:
            reconcile_missing_local_positions(
                positions,
                "账户心跳",
                snapshot_complete=True,
            )
        except Exception as _e:
            log.error("逐票持仓同步异常(不影响交易):%s", _e)
        local_positions = load_positions()
        # 同一只票可能有多条记录：09:20竞价种子单 + 09:30起的POV补单分片。
        # 直接按alias覆盖会让后一片顶掉前一片，导致用单片买价去算整笔收益
        # （2026-08-05华之杰：200股@46.38顶掉4800股@45.47，收益-4.44% vs 实际-2.61%）。
        # 这里按票加权合并成本，其余字段沿用最早那片（买入时间、计划平仓日等）。
        merged_by_code: dict[str, dict[str, Any]] = {}
        for lp in local_positions:
            if str(lp.get("status", "")).lower() not in {"open", "sell_pending"}:
                continue
            code = str(lp.get("ts_code", ""))
            try:
                shares = int(float(lp.get("shares", 0) or 0))
                price = float(lp.get("buy_price", 0) or 0)
            except (TypeError, ValueError):
                shares, price = 0, 0.0
            order_id = str(lp.get("order_id", ""))
            if code not in merged_by_code:
                merged = dict(lp)
                merged["_total_shares"] = shares
                merged["_total_cost"] = shares * price
                merged["_slices"] = 1
                # 告警去重状态要写回全部分片，只写第一片会让其余片下次重复推送。
                merged["_slice_order_ids"] = [order_id] if order_id else []
                notified = lp.get("notified_loss_thresholds") or []
                merged["notified_loss_thresholds"] = list(notified)
                merged_by_code[code] = merged
            else:
                merged = merged_by_code[code]
                merged["_total_shares"] += shares
                merged["_total_cost"] += shares * price
                merged["_slices"] += 1
                if order_id:
                    merged["_slice_order_ids"].append(order_id)
                # 任一分片已推送过的档位都算已推送，避免合并后重复告警。
                merged["notified_loss_thresholds"] = sorted(
                    {
                        str(x)
                        for x in (
                            list(merged.get("notified_loss_thresholds") or [])
                            + list(lp.get("notified_loss_thresholds") or [])
                        )
                    },
                    key=lambda x: float(x),
                    reverse=True,
                )
        for merged in merged_by_code.values():
            if merged["_total_shares"] > 0 and merged["_total_cost"] > 0:
                merged["shares"] = merged["_total_shares"]
                merged["buy_price"] = merged["_total_cost"] / merged["_total_shares"]

        local_pos_map: dict[str, dict[str, Any]] = {}
        for code, merged in merged_by_code.items():
            for alias in _ts_code_aliases(code):
                local_pos_map[alias] = merged
        notify_cfg = config.get("notify", {}) if isinstance(config, dict) else {}
        loss_thresholds = notify_cfg.get("position_loss_alert_thresholds_pct", [-5, -10, -15, -20, -30])
        try:
            loss_thresholds = sorted({float(x) for x in loss_thresholds if float(x) < 0}, reverse=True)
        except Exception:
            loss_thresholds = [-5.0, -10.0, -15.0, -20.0, -30.0]
        positions_dirty = False
        position_metadata_updates: dict[str, list[str]] = {}
        pos_parts = []
        ext_parts = []
        for p in live_positions:
            current_price = p.market_value / p.volume
            lp = {}
            for alias in _ts_code_aliases(p.ts_code):
                if alias in local_pos_map:
                    lp = local_pos_map[alias]
                    break
            if not lp:
                # 外部持仓(打新中签/人工买入,2026-07-17 用户拍板):不参与策略
                # 逻辑,不触发浮亏告警(转债波动误报+无本地记录导致每轮重复推),
                # 单独分段展示,与策略持仓彻底隔离。
                ext_parts.append(
                    f"{p.ts_code} ×{int(p.volume)} 市值{p.market_value / 10000:.2f}万")
                continue
            strategy_leg = str(lp.get("strategy_leg", "未知") or "未知").upper()
            name_s = str(lp.get("name") or getattr(p, "name", "") or "")
            buy_price = float(lp.get("buy_price", 0) or 0)
            if buy_price <= 0:
                buy_price = float(getattr(p, "cost_price", 0.0) or 0.0)
            # 成交回报时间才是复盘开仓时点；buy_time只是本地确认/补登记时刻。
            buy_time_text = _fmt_position_time(
                lp.get("traded_at") or lp.get("buy_time") or lp.get("buy_date")
            )
            exit_time_text = _fmt_position_time(
                lp.get("planned_exit_time") or lp.get("planned_exit_date"),
                default_time="14:56",
                trim_zero_seconds=True,
            )
            time_text = ""
            if buy_time_text:
                time_text += f"开{buy_time_text} "
            if exit_time_text:
                time_text += f"～{exit_time_text}平 "

            # 今日涨跌幅只依赖本地日线昨收；账户心跳不得为展示字段同步请求QMT行情。
            pre_close = float(pre_close_map.get(str(p.ts_code).upper(), 0.0) or 0.0)
            if pre_close > 0:
                chg_pct = (current_price - pre_close) / pre_close * 100
                chg_sign = "+" if chg_pct >= 0 else ""
                chg_str = f"今日{chg_sign}{chg_pct:.2f}% "
            else:
                chg_str = ""

            if buy_price > 0:
                pnl_pct = (current_price - buy_price) / buy_price * 100
                pnl_sign = "+" if pnl_pct >= 0 else ""
                notified_thresholds = {
                    str(x)
                    for x in (lp.get("notified_loss_thresholds") or [])
                }
                for threshold in loss_thresholds:
                    threshold_key = str(int(threshold)) if float(threshold).is_integer() else str(threshold)
                    if pnl_pct <= threshold and threshold_key not in notified_thresholds:
                        level = "critical" if threshold <= -15 else "timeSensitive"
                        call = threshold <= -15
                        _notify(
                            "position_risk",
                            f"⚠️ 持仓浮亏达到{threshold_key}%",
                            (
                                f"策略={strategy_leg} {p.ts_code} {lp.get('name', '')} 当前收益{pnl_pct:.2f}% "
                                f"买入{buy_price:.2f} 现价{current_price:.2f} "
                                f"持仓{int(p.volume)}股 市值{p.market_value / 10000:.2f}万"
                            ),
                            level=level,
                            call=call,
                        )
                        notified_thresholds.add(threshold_key)
                        lp["notified_loss_thresholds"] = sorted(
                            notified_thresholds,
                            key=lambda x: float(x),
                            reverse=True,
                        )
                        # 分片持仓要把去重状态写回全部分片，否则下次仍会重复推送。
                        slice_oids = [
                            oid for oid in (lp.get("_slice_order_ids") or []) if oid
                        ] or [str(lp.get("order_id", ""))]
                        for local_oid in slice_oids:
                            if local_oid:
                                position_metadata_updates[local_oid] = list(
                                    lp["notified_loss_thresholds"]
                                )
                        positions_dirty = True
                pos_parts.append(
                    f"策略={strategy_leg} {p.ts_code} {name_s} ×{int(p.volume)}股 "
                    f"{time_text}"
                    f"现价{current_price:.2f} "
                    f"{chg_str}"
                    f"收益{pnl_sign}{pnl_pct:.2f}% "
                    f"市值{p.market_value / 10000:.2f}万"
                )
            else:
                pos_parts.append(
                    f"策略={strategy_leg} {p.ts_code} {name_s} ×{int(p.volume)}股 "
                    f"{time_text}"
                    f"现价{current_price:.2f} "
                    f"{chg_str}"
                    f"市值{p.market_value / 10000:.2f}万"
                )
        if positions_dirty:
            # 心跳计算期间POV/主平仓可能已减少股数或关闭持仓。只把本轮新增的
            # 告警元数据合并到最新文件，禁止用旧快照整文件覆盖真实成交回写。
            with _positions_file_lock:
                fresh_positions = load_positions()
                for fresh in fresh_positions:
                    oid = str(fresh.get("order_id", ""))
                    if oid in position_metadata_updates:
                        fresh["notified_loss_thresholds"] = position_metadata_updates[oid]
                save_positions(fresh_positions)
        ext_text = ("  | 外部持仓(打新/人工,不参与策略)：" + "  ".join(ext_parts)) if ext_parts else ""
        log.info("✅ [账户] %s 总资产%.2f万 | 持仓：%s%s",
                 masked_acct, total_asset / 10000,
                 "  ".join(pos_parts) if pos_parts else "(无策略持仓)", ext_text)
    else:
        reconcile_missing_local_positions(
            positions,
            "账户心跳",
            snapshot_complete=True,
        )
        log.info("✅ [账户] %s | 账户%s 总资产%.2f万 | 无持仓",
                 now_str, masked_acct, total_asset / 10000)


def _print_account_status_query(log, broker_cfg, account, positions):
    """在QMT锁内查询账户和持仓，失败时按交易窗口重连或告警（从 _print_account_status 拆出，语句原样）。"""
    global _qmt_last_verified_at, _qmt_reconnect_count, _qmt_transport_busy_count
    with _qmt_lock:
        had_persistent_adapter = _qmt_adapter is not None
        try:
            adapter = _qmt_get(broker_cfg)
            account, positions = _qmt_query_account_positions(adapter)
            _qmt_last_verified_at = now_beijing().strftime("%Y-%m-%d %H:%M:%S")
            if _qmt_reconnect_count > 0:
                log.info("✅ QMT连接已恢复（第%d次心跳失败后恢复）", _qmt_reconnect_count)
                # 已推过内置桥接失联告警时，统一由锁外的成对恢复通知发送，避免重复推送。
                if qmt_is_critical_window() and not _qmt_inner_outage.get("alerted"):
                    _notify("connection", "✅ 账户重连成功", "QMT连接已恢复正常。")
                _qmt_reconnect_count = 0
            _qmt_transport_busy_count = 0
        except BrokerSnapshotInconsistentError as snapshot_err:
            # 账户/持仓/委托查询已经有返回，这是账务语义门失败，
            # 不是连接断开。原会话必须保留，否则会把可用QMT主动打成掉线。
            _qmt_reconnect_count = 0
            _qmt_transport_busy_count = 0
            _record_broker_snapshot_inconsistent(
                snapshot_err,
                log,
                context="账户心跳",
            )
            return True, None, None, None
        except QMTReconnectBackoffError as backoff_err:
            if _record_qmt_inner_heartbeat_stale(backoff_err, log):
                return True, None, None, None
            write_broker_health(
                "unavailable",
                error=backoff_err,
                failure_count=_qmt_reconnect_count,
            )
            log.info("QMT连接故障仍在统一退避窗口，本轮不新建会话：%s", backoff_err)
            if qmt_is_critical_window():
                _request_qmt_reconnect_stalled_recovery(backoff_err)
            return True, None, None, None
        except Exception as first_err:
            if _is_qmt_inner_heartbeat_stale(first_err):
                _qmt_reconnect_count += 1
                # 仅丢弃外部适配器引用，使模型恢复后能重新握手；不操作客户端。
                _qmt_reset()
                _record_qmt_inner_heartbeat_stale(first_err, log)
                return True, None, None, None
            if _request_qmt_resource_recovery(first_err):
                return True, None, None, None
            if _is_qmt_inner_file_transport_busy(first_err):
                # 文件通道本轮确实不可用，所以保持 fail-closed；但内置模型、账户
                # 和柜台会话并未断开，不能调用 _qmt_reset 主动拆掉持久适配器。
                _qmt_transport_busy_count += 1
                write_broker_health(
                    "transport_busy",
                    error=first_err,
                    failure_count=_qmt_transport_busy_count,
                )
                log.warning(
                    "QMT内置文件通道短暂被占用（连续%d次），本轮账户派生动作已阻断；"
                    "保留现有QMT会话，下轮继续验证：%s",
                    _qmt_transport_busy_count,
                    first_err,
                )
                if _qmt_transport_busy_count >= 3 and qmt_is_critical_window():
                    _notify_once_per(
                        "qmt_inner_transport_busy",
                        300,
                        "⚠️ QMT本机通道持续被占用",
                        "QMT账户仍保持登录，但本机文件通道连续无法读写。"
                        "系统已阻断本轮开平仓派生动作并保留原会话，请检查Windows文件占用。",
                        level="timeSensitive",
                    )
                return True, None, None, None
            _qmt_transport_busy_count = 0
            _qmt_reset()
            _qmt_reconnect_count += 1
            write_broker_health(
                "unavailable",
                error=first_err,
                failure_count=_qmt_reconnect_count,
            )
            critical_window = qmt_is_critical_window()
            last_ok = _qmt_last_verified_at or "本轮启动后尚未验证成功"
            if not critical_window and _qmt_reconnect_count < 3:
                log.info(
                    "QMT账户连接状态=未验证/不可用（非交易时段第%d/3次，最后验证成功=%s；暂不推送断连，稍后低频重试）：%s",
                    _qmt_reconnect_count,
                    last_ok,
                    first_err,
                )
                return True, None, None, None

            if critical_window:
                log.warning(
                    "⚠️ QMT账户连接状态=不可用（第%d次，最后验证成功=%s），立刻重连：%s",
                    _qmt_reconnect_count,
                    last_ok,
                    first_err,
                )
            else:
                log.info(
                    "QMT账户连接状态=未验证/不可用（非交易时段连续%d次，最后验证成功=%s），开始后台静默重连：%s",
                    _qmt_reconnect_count,
                    last_ok,
                    first_err,
                )

            # 关键窗口刚断连时告警；非关键时段只写日志，避免周末/夜间刷通知。
            if critical_window and _qmt_reconnect_count == 1:
                _notify("connection", "🔌 账户断连", "QMT连接断开，正在自动重连，请关注。",
                        level="critical", call=False)
            if not had_persistent_adapter:
                # 本轮第一次动作已经是真实connect并且失败，_qmt_connect已设置
                # 统一退避。旧代码紧接着再调用一次_qmt_get，只会100%被自己刚
                # 设置的退避门拒绝，也让“第3轮完整扫描”永远没有机会成为下一次
                # 真实连接。等待下一轮；_qmt_get_raw会在第3次真实建连自动升级。
                if critical_window:
                    _request_qmt_reconnect_stalled_recovery(first_err)
                return True, None, None, None
            try:
                if critical_window:
                    log.info("QMT自动重连开始（第%d次）", _qmt_reconnect_count)
                    # 前两轮只复用最近成功session；第3轮才唯一一次
                    # 扫备用path/session。之后回到首选session并服从进程级退避，
                    # 避免一次故障每15秒新建十个XtQuantTrader。
                    allow_full_scan = _qmt_reconnect_count == 3
                else:
                    allow_full_scan = _qmt_reconnect_count == 3
                    scan_desc = "完整扫描备用session/path" if allow_full_scan else "首选session"
                    log.info(
                        "QMT非交易时段后台静默重连开始（第%d次，%s）",
                        _qmt_reconnect_count,
                        scan_desc,
                    )
                adapter = _qmt_get(broker_cfg, allow_full_scan=allow_full_scan)
                account, positions = _qmt_query_account_positions(adapter)
                _qmt_last_verified_at = now_beijing().strftime("%Y-%m-%d %H:%M:%S")
                log.info("✅ QMT重连成功（第%d次恢复）", _qmt_reconnect_count)
                if critical_window and not _qmt_inner_outage.get("alerted"):
                    _notify("connection", "✅ 账户重连成功", "QMT连接已恢复正常。")
                _qmt_reconnect_count = 0
            except BrokerSnapshotInconsistentError as snapshot_err:
                # connect/query已经恢复，只是快照语义不自洽；结束连接重试计数。
                _qmt_reconnect_count = 0
                _record_broker_snapshot_inconsistent(
                    snapshot_err,
                    log,
                    context="连接恢复后快照复核",
                )
                return True, None, None, None
            except QMTReconnectBackoffError as backoff_err:
                write_broker_health(
                    "unavailable",
                    error=backoff_err,
                    failure_count=_qmt_reconnect_count,
                )
                log.info("QMT统一退避门拒绝本轮重复建连：%s", backoff_err)
                if critical_window:
                    _request_qmt_reconnect_stalled_recovery(backoff_err)
                return True, None, None, None
            except Exception as retry_err:
                if _request_qmt_resource_recovery(retry_err):
                    return True, None, None, None
                write_broker_health(
                    "unavailable",
                    error=retry_err,
                    failure_count=_qmt_reconnect_count,
                )
                if critical_window:
                    log.warning("⚠️ QMT重连失败（第%d次），等待下次重试：%s",
                                _qmt_reconnect_count, retry_err)
                else:
                    log.info("QMT非交易时段静默重连未恢复（第%d次），下次低频重试：%s",
                             _qmt_reconnect_count, retry_err)
                # 仅关键窗口连续多次失败时告警；非交易时段不升级为持续响铃。
                if critical_window and _qmt_reconnect_count >= 3:
                    _notify("system_error", "❌ QMT持续掉线",
                            "QMT连接已连续多次重连失败，实盘下单/平仓可能受影响，请立即检查。",
                            level="critical", call=True)
                    _request_qmt_reconnect_stalled_recovery(retry_err)
                return True, None, None, None
    return False, None, account, positions


def _print_account_status(log: Any) -> None:
    """账户信息轮询（后台线程）：复用持久连接，查询无需重新握手。
    只有 query_account/query_positions 成功返回，才算账户连接已验证可用。
    关键交易窗口账户不可用时立刻重连和告警；非交易时段只做低频恢复尝试。"""
    global _qmt_reconnect_count, _qmt_transport_busy_count
    global _qmt_last_verified_at, _last_account_has_position
    now_str = now_beijing().strftime("%Y-%m-%d %H:%M:%S")
    try:
        config = load_json_config(PROJECT_ROOT / "config" / "config.json")
        qmt_on = (config.get("broker_adapter_enabled") and config.get("qmt_enabled")
                  and config.get("broker", {}).get("enabled"))
        if not qmt_on:
            write_broker_health("disabled")
            log.info("✅ [账户] %s | 程序正常 | QMT未启用", now_str)
            return
        broker_cfg = config.get("broker", {})
    except Exception as e:
        write_broker_health("unavailable", error=f"读取配置失败：{e}")
        log.error("❌ 读取配置失败：%s", e)
        return

    # 平仓窗口(14:54:30~14:58)心跳静默：不与主平仓、撤单和竞价兜底抢QMT锁。
    _t = now_beijing().time()
    if datetime.time(14, 54, 30) <= _t < datetime.time(14, 58):
        return
    account = positions = None
    _done, _value, account, positions = _print_account_status_query(log, broker_cfg, account, positions)
    if _done:
        return _value

    # 只有账户与持仓查询都通过语义/自洽校验后，才允许用券商真实股数恢复
    # 近期被自动误清的策略身份。放在QMT锁外执行，避免持仓文件写入和通知
    # 占用唯一券商通道；恢复仍早于旧仓门禁、展示及平仓线程下一轮读取。
    try:
        restore_ghost_cleared_strategy_positions(positions, "账户心跳/重连")
    except Exception as exc:
        # 本轮不能确认策略身份就停止本轮账户派生动作；只记录并等待下一轮，
        # 不让后台线程异常退出，也不把该票降级成外部仓或放行开仓。
        log.exception("策略仓身份恢复异常，本轮停止并等待下一轮重试：%s", exc)
        return
    now_str = now_beijing().strftime("%Y-%m-%d %H:%M:%S")
    acct_id = str(account.account_id or "")
    write_broker_health("verified", account_id=acct_id)
    _notify_qmt_inner_outage_recovered(log)
    _note_broker_snapshot_ok(log)
    masked_acct = _mask_account(acct_id)
    total_asset = float(getattr(account, "total_asset", 0.0) or 0.0)
    _check_capacity_wall_milestone(total_asset, config, log)
    live_positions = [p for p in (positions or []) if int(getattr(p, "volume", 0) or 0) > 0]
    pre_close_map = _account_status_pre_close_map(
        [str(getattr(position, "ts_code", "")) for position in live_positions]
    )
    # 只认策略持仓:打新中签转债/股票等外部持仓不算"有持仓"(2026-07-23 用户重申)
    _last_account_has_position = _broker_has_strategy_position(positions)
    _record_account_daily(account, live_positions)
    return _print_account_status_report(log, live_positions, masked_acct, positions, now_str, config, total_asset, pre_close_map)


def check_qmt_connection(*, allow_full_scan: bool | None = None) -> bool:
    global _qmt_last_verified_at, _last_account_has_position, _qmt_reconnect_count

    log = logger()
    try:
        config = load_json_config(PROJECT_ROOT / "config" / "config.json")
        if not (config.get("broker_adapter_enabled") and config.get("qmt_enabled") and
                config.get("broker", {}).get("enabled")):
            log.info("QMT 未启用，跳过连接检查")
            return True

        # 启动门禁必须建立主进程自己的持久连接，而不是只用子进程探测。
        # 否则会出现“启动验证成功，但账户心跳第一次使用QMT又重新连接并超时”的双连接口径。
        broker_config = config.get("broker", {})
        scan_desc = "完整扫描备用path/session" if allow_full_scan else "上次成功path/session优先"
        log.info("QMT启动门禁：建立主进程持久连接并验证账户/持仓（%s；不并发抢QMT）。", scan_desc)
        with _qmt_lock:
            adapter = _qmt_get(broker_config, allow_full_scan=allow_full_scan)
            account, positions = _qmt_query_account_positions(adapter)

        adapter_config = adapter.get_serialized_attribute("config", None)
        account_id = str(
            getattr(account, "account_id", "")
            or getattr(adapter_config, "account_id", "")
        )
        available_cash = float(getattr(account, "available_cash", 0.0) or 0.0)
        _qmt_last_verified_at = now_beijing().strftime("%Y-%m-%d %H:%M:%S")
        # 只认策略持仓:外部持仓(打新中签/人工)不算(2026-07-23 用户重申)
        _last_account_has_position = _broker_has_strategy_position(positions)
        _qmt_reconnect_count = 0
        log.info(
            "✅ QMT连接成功且账户已验证：账户 %s，可用资金 %.0f 元（主进程持久连接，path=%s session=%s）",
            _mask_account(account_id),
            available_cash,
            adapter.get_serialized_attribute("_active_qmt_path", ""),
            adapter.get_serialized_attribute("_active_session_id", ""),
        )
        write_broker_health("verified", account_id=account_id)
        return True
    except Exception as e:
        global _LAST_QMT_ERROR_TEXT
        _LAST_QMT_ERROR_TEXT = str(e)   # 供门禁判断是否为套接字资源耗尽
        inner_stale = _record_qmt_inner_heartbeat_stale(e, log)
        write_broker_health("unavailable", error=e)
        if not inner_stale:
            log.error("❌ QMT主连接验证失败：%s", e)
        try:
            with _qmt_lock:
                _qmt_reset()
        except Exception:
            pass  # 可以忽略：已在连接失败处理中，重置失败由下一轮重连处理
        # 失败连接对象可能仍被引用（xtquant 内部持有线程/套接字）。主动触发一次
        # 回收，尽量把 Python 侧能释放的释放掉；底层 C++ 资源仍依赖库自身实现。
        try:
            import gc
            gc.collect()
        except Exception:
            pass  # 可以忽略：只是尽力回收内存，失败无影响
        # 启动门禁会持续重试；外层 keeper 仅在连续不可用达到配置阈值后统一告警，
        # 避免一次瞬时握手失败就发送维护误报，也避免 daemon/keeper 双重重复通知。
        return False


def wait_for_qmt_startup_gate() -> None:
    """QMT 启动门禁：账户未验证成功前，不进入启动检查和主循环。

    这里验证的是主守护进程自己的持久 QMT 连接。
    启动成功后，账户心跳与盘前下单都复用同一个连接，避免多进程互抢QMT session。
    """
    log = logger()
    round_no = 0
    blocked_since = time.monotonic()
    try:
        startup_alert_after = max(
            30,
            int(
                load_json_config(PROJECT_ROOT / "config" / "config.json")
                .get("broker", {})
                .get("startup_outage_alert_after_sec", 120)
            ),
        )
    except Exception:
        startup_alert_after = 120
    while True:
        round_no += 1
        # 退避策略（2026-07-27 事故修复）：QMT 长时间不可用时，旧实现每 10 秒做一次
        # 全量扫描（10 个 path/session 组合），38 小时累计 13756 轮 ≈ 13.7 万次 connect，
        # 把 Windows 套接字资源耗尽（WinError 10055 系统缓冲区/队列已满），导致 QMT
        # 恢复登录后程序反而连不上，交易日 09:20/09:30 开仓窗口全部空过。
        #   前 3 轮：全量扫描 + 10 秒（覆盖"刚 stop 旧 daemon、session 被占"的正常场景）
        #   4~10 轮：只试首选 session + 30 秒（少开套接字，给终端留登录窗口）
        #   10 轮以后：只试首选 session + 300 秒（QMT 确实不在，纯等待，不再消耗资源）
        if round_no <= 3:
            allow_full_scan, wait_sec = True, 10
        elif round_no <= 10:
            allow_full_scan, wait_sec = False, 30
        else:
            allow_full_scan, wait_sec = False, 300
        log.info("QMT启动门禁：第%d轮验证账户连接（%s，失败后等%d秒），验证成功前不执行启动检查/下次任务。",
                 round_no, "全量扫描" if allow_full_scan else "仅首选session", wait_sec)
        if check_qmt_connection(allow_full_scan=allow_full_scan):
            log.info("QMT启动门禁：账户连接已验证，继续启动流程。")
            return
        write_heartbeat("qmt_blocked")
        if (not _is_qmt_inner_heartbeat_stale(_LAST_QMT_ERROR_TEXT)
                and time.monotonic() - blocked_since >= startup_alert_after):
            _notify_once_per(
                "qmt_startup_blocked",
                1800,
                "⚠️ QMT启动门禁持续阻断",
                f"账户已连续{startup_alert_after // 60}分钟以上无法完成QMT查询验证。"
                "daemon自己会持续重连，交易调度尚未启动；请检查QMT是否登录。"
                "keeper只负责进程心跳，不参与本判断。",
                level="timeSensitive",
            )
        # 资源耗尽自锁检测（2026-07-27 事故根治）：xtquant 的 XtQuantTrader 在
        # start()/connect() 失败时不会完全回收其内部套接字/线程（第三方库行为，
        # 我们已调用 stop() 但无法保证其内部释放）。一旦系统报套接字资源耗尽，
        # 继续重试既徒劳（资源没了必然再失败）又会加剧泄漏，把自己越锁越死——
        # 必须立刻停止高频重试、退到最长间隔，并强告警要求人工重启虚拟机。
        if _is_socket_resource_exhausted(_LAST_QMT_ERROR_TEXT):
            # 2026-07-27 实测：套接字资源由本进程持有，进程退出即释放（当天 stop→start
            # 未重启虚拟机即恢复）。因此不再"退到长间隔干等人工"，而是主动退出，
            # 由 keeper 拉起全新进程 = 资源清零后继续重试，实现无人值守自愈。
            log.error(
                "🛑 QMT启动门禁：检测到套接字资源耗尽（WinError 10055 等）。"
                "本进程资源已污染，继续重试无意义；主动退出，由 keeper 拉起全新进程自愈。"
            )
            _notify_once_per(
                "qmt_socket_exhausted", 1800,
                "🔄 资源耗尽，程序自动重启中",
                "QMT连接报套接字资源耗尽，daemon 主动退出并由守护脚本拉起全新进程"
                "（资源清零后继续重连）。若持续未恢复，请检查QMT是否登录；"
                "持仓到期时如程序仍未恢复，请用手机App手动平仓。",
                level="timeSensitive",
            )
            write_broker_health(
                "restarting",
                error=_LAST_QMT_ERROR_TEXT,
                failure_count=round_no,
            )
            write_heartbeat("qmt_exhausted_restarting")
            time.sleep(3)
            raise SystemExit(EXIT_CODE_SOCKET_EXHAUSTED)
        log.error("QMT启动门禁：账户连接未验证成功，%d秒后继续重试；不会进入启动检查和任务调度。"
                  "（长时间不通请检查QMT是否登录）", wait_sec)
        time.sleep(wait_sec)


def _recover_trade_execution_state_once() -> RecoveryOutcome:
    """在任何交易线程启动前，用券商真实状态恢复统一交易意图。"""
    config = load_json_config(PROJECT_ROOT / "config" / "config.json")
    broker_cfg = config.get("broker", {})
    with _qmt_lock:
        adapter = _qmt_get(broker_cfg)
        account, positions, orders, trades = _trade_recovery_broker_snapshot(adapter)
    broker_online = _account_broker_online(account)
    # 启动恢复门禁已经拿到两轮明确成功的券商事实快照。先恢复近期自动误清的
    # 策略仓，再做事务意图对账和持仓投影；这样后续启动平仓检查、止盈预挂、
    # 旧仓阻断读取到的都是恢复后的权威本地状态。
    restore_ghost_cleared_strategy_positions(positions, "启动交易恢复")
    outcome = TradeRecoveryCoordinator(_trade_intent_store()).recover(
        daemon_boot_id=_DAEMON_BOOT_ID,
        account_fingerprint=_exit_account_fingerprint(),
        business_date=today_beijing().strftime("%Y%m%d"),
        positions=positions or [],
        orders=orders or [],
        trades=trades or [],
        broker_online=broker_online,
    )
    # 2026-12-03：有核实不了的意图也照样补写其它已成交的买单（只补写有成交、还没进持仓的，和那几笔无关）
    _project_recovered_buy_intents(positions or [])
    return outcome


def _trade_recovery_broker_snapshot(adapter: Any, *, retain_all_observations: bool = False) -> tuple[Any, Any, Any, Any]:
    """由持有 QMT 锁的调用方获取持仓、委托、成交及账户在线状态。"""
    first_positions = adapter.query_positions()
    first_orders = adapter.query_orders()
    trades = adapter.query_trades()
    # 再读一次委托和仓位，吸收查询期间刚到达的成交回报。
    orders = adapter.query_orders()
    # 持仓必须连同账户资产走统一结构、代码和资产自洽校验。
    account, positions = _qmt_query_account_positions(adapter)
    if not all(isinstance(rows, (list, tuple)) for rows in (first_positions, first_orders, positions, orders, trades)):
        raise BrokerSnapshotInconsistentError("交易恢复的仓位、委托或成交查询未返回完整列表")
    if retain_all_observations:
        # 跨日失效只做“是否出现过”的判断，两轮里任一轮见到同票证据就保持隔离。
        return account, [*first_positions, *positions], [*first_orders, *orders], trades
    return account, positions, orders, trades


def _account_broker_online(account: Any) -> bool:
    """本轮账户快照说明券商交易服务器在线（2026-12-03）：取到了券商原始账户行，且状态字段没有
    “登录失败、初始化、断开、未连接、未登录”。供启动和盘中恢复核实无单号买单使用，
    没有原始账户行时按不在线。"""

    raw = getattr(account, "raw", None)
    if not isinstance(raw, dict) or not raw:
        return False
    return not link_down_status(raw)


def _recovered_buy_exit_n_days(intent: dict[str, Any]) -> int:
    """恢复冻结退出周期；旧E竞价意图（E 2026-12-18删除，只剩历史意图）必须有原POV证据，不能套用两天默认值。"""
    metadata = dict(intent.get("metadata") or {})
    raw = metadata.get("exit_n_days")
    if raw is None and not intent.get("planned_exit_date") and str(intent.get("strategy_leg", "")).upper() == "E":
        state = _pov_load_state()
        matching = [item for item in state.get("items", [])
                    if str(state.get("date", "")) == str(intent.get("business_date", ""))
                    and str(item.get("strategy_leg", "")).upper() == "E"
                    and _normalize_ts_code(item.get("ts_code", "")) == _normalize_ts_code(intent.get("ts_code", ""))
                    and str(item.get("signal_date", "")) == str(intent.get("signal_date", ""))]
        if not matching or any(item.get("exit_n") is None for item in matching):
            raise RuntimeError("E已成意图缺少冻结退出周期，禁止按默认两天回写持仓")
        periods = {str(item["exit_n"]) for item in matching}
        if len(periods) != 1:
            raise RuntimeError("E已成意图冻结退出周期存在分歧")
        raw = next(iter(periods))
    if raw is None:
        return 2  # 有明确退出日期时不会使用此值；其他旧意图保持原恢复行为。
    value = float(raw)
    if not math.isfinite(value) or value < 1 or not value.is_integer():
        raise RuntimeError("已成意图冻结退出周期非法")
    return int(value)


def _project_recovered_buy_intents(
    broker_positions: Any,
    *,
    only_intent_ids: set[str] | None = None,
    execution_channel: str = "启动交易恢复",
) -> int:
    """将已由QMT确认成交的BUY意图补写到positions.json。

    这是“券商已成交、daemon在record_buy前退出”的通用恢复闭环。
    只使用意图累计成交量和券商真实持仓交叉确认；数量对不上就抛错，
    让启动恢复门禁持续阻断，不会猜测归属。

    only_intent_ids：盘中只补写这些意图（2026-12-03：晚到的委托、调用方已放弃后才在券商出现的委托，
    策略流程不知道它们，成交要由这里计入持仓、按计划卖出日卖出）；其余意图由各策略流程自己记账，
    盘中不碰，免得和策略流程同时写同一笔。
    """
    store = _trade_intent_store()
    account = _exit_account_fingerprint()
    intents = store.list_buy_intents_requiring_position_projection(
        account_fingerprint=account
    )
    if only_intent_ids is not None:
        intents = [item for item in intents if str(item.get("intent_id", "")) in only_intent_ids]
    if not intents:
        return 0
    broker_by_code = {
        str(item["ts_code"]): item
        for item in normalize_broker_positions(broker_positions or [])
    }
    projected_count = 0
    for intent in intents:
        intent_id = str(intent["intent_id"])
        order_id = str(intent.get("broker_order_id", "") or "")
        ts_code = _normalize_ts_code(intent.get("ts_code", ""))
        filled_qty = max(int(intent.get("filled_qty", 0) or 0), 0)
        metadata = dict(intent.get("metadata") or {})
        with _positions_file_lock:
            local_positions = load_positions()
        same_order = next(
            (
                p for p in local_positions
                if str(p.get("order_id", "")) == order_id
                or order_id in {str(item) for item in p.get("component_order_ids", [])}
            ),
            None,
        )
        already_local = max(
            int((same_order or {}).get("entry_shares", (same_order or {}).get("shares", 0)) or 0),
            0,
        )
        if already_local >= filled_qty:
            store.mark_position_projected(intent_id, filled_qty)
            projected_count += 1
            continue

        broker_position = broker_by_code.get(ts_code)
        broker_qty = max(int((broker_position or {}).get("volume", 0) or 0), 0)
        other_local_qty = sum(
            max(int(p.get("shares", 0) or 0), 0)
            for p in local_positions
            if str(p.get("status", "")).lower() in {"open", "sell_pending"}
            and _normalize_ts_code(p.get("ts_code", "")) == ts_code
            and str(p.get("order_id", "")) != order_id
        )
        attributable_qty = max(broker_qty - other_local_qty, 0)
        if attributable_qty < filled_qty:
            raise RuntimeError(
                f"已成买入意图无法唯一投影到券商持仓:"
                f"intent={intent_id} order={order_id} {ts_code} "
                f"已成={filled_qty} 券商持仓={broker_qty} 其他本地归属={other_local_qty}"
            )
        average_price = float(intent.get("avg_fill_price", 0.0) or 0.0)
        if average_price <= 0:
            average_price = float((broker_position or {}).get("cost_price", 0.0) or 0.0)
        if average_price <= 0:
            raise RuntimeError(
                f"已成买入意图缺少可验证成交价:intent={intent_id} order={order_id}"
            )
        record_buy(
            order_id=order_id,
            ts_code=ts_code,
            name=str(metadata.get("name", "") or ""),
            signal_date=str(intent.get("signal_date", "") or intent.get("business_date", "")),
            buy_date=str(intent.get("business_date", "")),
            shares=filled_qty,
            buy_price=average_price,
            strategy_leg=str(intent.get("strategy_leg", "") or "").upper(),
            exit_n_days=_recovered_buy_exit_n_days(intent),
            traded_at=str(metadata.get("traded_at", "") or ""),
            execution_channel=execution_channel,
            planned_order_qty=int(intent.get("target_qty", 0) or filled_qty),
            planned_exit_date_override=str(intent.get("planned_exit_date", "") or ""),
            strategy_branch_id=str(metadata.get("strategy_branch_id", "") or ""),
            condition_profile_ids=str(
                metadata.get("condition_profile_ids", "") or ""
            ),
            exit_rule=str(metadata.get("exit_rule", "") or ""),
        )
        # 必须先成功落positions.json，才允许在事务账本标记“已投影”。
        store.mark_position_projected(intent_id, filled_qty)
        projected_count += 1
        logger().warning(
            "✅ [交易恢复] 已将券商真实买入成交补写为策略持仓: %s %s %d股 order_id=%s",
            intent.get("strategy_leg", ""), ts_code, filled_qty, order_id,
        )
    return projected_count


def _quarantine_unresolved_intents(outcome: RecoveryOutcome) -> None:
    """启动对账核实不了的意图：记“发起它的进程已不在”（以后在券商查到按晚到委托处理：未成交的撤掉、
    已成交的计入持仓按计划卖出），推送一次（2026-12-03）。"""

    store = _trade_intent_store()
    items = []
    buy_count = 0
    for item in outcome.unresolved:
        intent_id = str(item.get("intent_id", "") or "")
        current = store.get_intent(intent_id) if intent_id else None
        if current is not None:
            status = str(current["status"])
            try:
                store.transition_intent(intent_id, status, expected_statuses={status},
                                        reason="启动对账核实不了，隔离并交后台继续核实",
                                        metadata_patch={"caller_gave_up": True})
            except Exception as exc:
                logger().warning("隔离意图%s时补记标记失败（不影响隔离）：%s", intent_id, exc)
            is_buy = str(current.get("side", "")).upper() == "BUY"
            buy_count += int(is_buy)
            items.append(f"{current.get('strategy_leg', '')} {current.get('ts_code', '')} {'买入' if is_buy else '卖出'}")
        logger().warning("⚠️ [交易恢复] 隔离核实不了的意图 %s %s：%s", item.get("ts_code", ""), intent_id,
                         item.get("reason", ""))
    write_broker_health("trade_recovery_quarantined", error="；".join(items[:3]))
    # 2026-12-16：卖单隔离不挡任何买入（统一下单入口只拿未终态的“买入”意图做同族互斥），
    # 旧文案一律写“所在策略核实前不再买入”，让人误以为明天不能开仓。按买卖分开说明。
    if buy_count:
        effect = ("其中买单所在资金族（ACE/M/L）核实前不再买入；卖单不影响任何开仓，"
                  "卖出照常，其余策略照常交易")
    else:
        effect = "都是卖单，不影响任何开仓和买入，卖出照常、交易照常"
    _notify_once_per(
        "trade_recovery_quarantined", 1800, "⚠️ 有委托结果未知，已隔离，其余交易照常",
        f"{len(items)}笔委托在券商查不到唯一对应（{'；'.join(items[:5])}）。{effect}；"
        "后台每30秒查一次券商当日委托，核实后再推送。",
        level="timeSensitive",
    )


_UNKNOWN_RECONCILE_INTERVAL_SEC = 30


def _unknown_order_reconciler() -> None:
    """后台线程：交易日09:10~15:30每30秒核实结果未知的委托、处理晚到的委托（2026-12-03）。"""

    log = logger()
    while not _PROCESS_RECOVERY_EVENT.is_set():
        try:
            now = now_beijing()
            if is_trade_day(now.date()) and datetime.time(9, 10) <= now.time() <= datetime.time(15, 30):
                _reconcile_unknown_orders_once()
        except Exception as exc:
            log.error("后台核实结果未知的委托失败（30秒后再试）：%s", exc)
        time.sleep(_UNKNOWN_RECONCILE_INTERVAL_SEC)


def _describe_intent(row: dict[str, Any]) -> str:
    metadata = dict(row.get("metadata") or {})
    side = "买入" if str(row.get("side", "")).upper() == "BUY" else "卖出"
    return (f"策略={row.get('strategy_leg', '')} {row.get('ts_code', '')} {metadata.get('name', '')} "
            f"{side}{int(row.get('target_qty', 0) or 0)}股")


def _reconcile_unknown_orders_once() -> dict[str, list[dict[str, Any]]]:
    config = load_json_config(PROJECT_ROOT / "config" / "config.json")
    if not (config.get("broker_adapter_enabled") and config.get("qmt_enabled")
            and config.get("broker", {}).get("enabled")):
        return {}
    broker_cfg = config.get("broker", {})
    with _qmt_lock:
        adapter = _qmt_get(broker_cfg)
        report = adapter.reconcile_unknown_intents()
        business_date = today_beijing().strftime("%Y%m%d")
        cross_day_ids = [
            str(row["intent_id"]) for row in report.get("pending", [])
            if TradeRecoveryCoordinator.is_cross_day_unknown_buy(row, business_date)
        ]
        if cross_day_ids:
            try:
                account, positions, orders, trades = _trade_recovery_broker_snapshot(
                    adapter, retain_all_observations=True,
                )
            except Exception as exc:
                # 无法取得完整快照时保留隔离，其它已获得的核实结果仍继续处理。
                logger().warning("[跨日委托核实] 券商快照不可用，保留未知买单：%s", exc)
            else:
                released = TradeRecoveryCoordinator(_trade_intent_store()).release_cross_day_unknown_buys(
                    cross_day_ids, account_fingerprint=_exit_account_fingerprint(), business_date=business_date,
                    broker_online=_account_broker_online(account), positions=positions, orders=orders, trades=trades,
                )
                if released:
                    report["expired_cross_day"] = released
                    released_ids = {row["intent_id"] for row in released}
                    report["pending"] = [row for row in report["pending"] if row["intent_id"] not in released_ids]
    log = logger()
    for row in report.get("expired_cross_day", []):
        log.warning("✅ [后台跨日核实] %s 零成交、无同票持仓/当日委托/成交，旧买单已失效", _describe_intent(row))
        _notify("buy_result", "✅ 跨日未知买单已核实",
                f"{_describe_intent(row)}：券商在线，账本零成交且无同票持仓、当日委托或成交，旧买单已失效。"
                "解除该笔对同策略新买入的限制。", level="timeSensitive")
    for row in report.get("resolved", []):
        log.warning("✅ [后台核实] %s 在券商查到委托%s，已按真实状态记账：%s", _describe_intent(row),
                    row.get("broker_order_id", ""), row.get("status", ""))
        _notify("buy_result", "✅ 结果未知的委托已核实",
                f"{_describe_intent(row)}：券商有这张委托（{row.get('broker_order_id', '')}），已按真实状态记账。",
                level="timeSensitive")
    for row in report.get("not_delivered", []):
        log.warning("✅ [后台核实] %s 券商在线、连续两轮查不到，认定没送达", _describe_intent(row))
        _notify("buy_result", "✅ 结果未知的委托已核实：没送达",
                f"{_describe_intent(row)}：券商在线，连续两轮查当日委托都没有这笔，认定没送达、已取消"
                + ("；同策略恢复正常买入。" if str(row.get("side", "")).upper() == "BUY"
                   else "；卖出由平仓看门狗按同样规则补挂。"), level="timeSensitive")
    for row in report.get("late", []):
        log.error("⚠️ [晚到委托] %s 在券商出现，委托%s，状态%s", _describe_intent(row),
                  row.get("broker_order_id", ""), row.get("status", ""))
        _notify("buy_result", "⚠️ 晚到的委托在券商出现",
                f"{_describe_intent(row)}：原先认定没送达或已放弃，现在券商当日委托里有这张（{row.get('broker_order_id', '')}，"
                f"状态{row.get('status', '')}）。"
                + ("还没成交的部分能撤就撤，已成交的计入持仓、按计划卖出日卖出。"
                   if str(row.get("side", "")).upper() == "BUY"
                   else "卖单保留不撤，平仓核算已把它算进去，不会重复卖。"),
                level="timeSensitive", call=True)
    _handle_late_intents(broker_cfg)
    return report


def _is_late_intent(row: dict[str, Any]) -> bool:
    metadata = dict(row.get("metadata") or {})
    return bool(metadata.get("late_arrival") or metadata.get("caller_gave_up"))


def _handle_late_intents(broker_cfg: dict[str, Any]) -> None:
    """晚到的买单：没成交完的能撤就撤（策略流程不知道它，留着会多买），已成交的计入持仓、
    按计划卖出日卖出（2026-12-03）。

    晚到的卖单不撤：它做的正是要做的事。平仓核算按券商委托备注把它算进已卖/在途，不会重复卖；
    午后连续竞价的余单由14:56:20收盘交接按备注统一撤掉、14:57按集合竞价重报，止盈单由止盈线程认领。"""

    from src.market_rules import order_cancel_allowed
    from src.trade_intent_store import STATUS_PARTIALLY_FILLED, STATUS_RECOVERY_REQUIRED, STATUS_SUBMITTED, TERMINAL_STATUSES

    store = _trade_intent_store()
    account = _exit_account_fingerprint()
    today = today_beijing().strftime("%Y%m%d")
    log = logger()
    open_late = [
        row for row in store.list_recoverable_intents(account_fingerprint=account, business_date_on_or_before=today)
        if str(row.get("business_date", "")) == today and _is_late_intent(row)
        and str(row.get("side", "")).upper() == "BUY"
        and str(row.get("broker_order_id", "") or "") and str(row.get("status", "")) != STATUS_RECOVERY_REQUIRED
    ]
    for row in open_late:
        order_id = str(row["broker_order_id"])
        with _qmt_lock:
            proxy = _qmt_get(broker_cfg)
            proxy.get_order_fill(order_id)  # 按券商真实状态更新这笔意图
        current = store.get_intent(str(row["intent_id"])) or row
        if str(current.get("status", "")) in {STATUS_SUBMITTED, STATUS_PARTIALLY_FILLED} and order_cancel_allowed(now_beijing()):
            try:
                with _qmt_lock:
                    _qmt_get(broker_cfg).cancel_order(order_id)
                log.warning("⚠️ [晚到委托] 已撤 %s 委托%s 还没成交的部分", _describe_intent(current), order_id)
            except Exception as exc:
                log.error("⚠️ [晚到委托] 撤 %s 委托%s 失败（30秒后再试）：%s", _describe_intent(current), order_id, exc)
    after_close = now_beijing().time() >= datetime.time(15, 0)  # 收盘后不会再成交，部成的也按已成交量计入
    to_project = {
        str(row["intent_id"])
        for row in store.list_buy_intents_requiring_position_projection(account_fingerprint=account)
        if _is_late_intent(row) and (str(row.get("status", "")) in TERMINAL_STATUSES or after_close)
    }
    if not to_project:
        return
    with _qmt_lock:
        _account, positions = _qmt_query_account_positions(_qmt_get(broker_cfg))
    projected = _project_recovered_buy_intents(positions or [], only_intent_ids=to_project,
                                               execution_channel="晚到委托补记")
    if projected:
        _notify("buy_result", "⚠️ 晚到委托的成交已计入持仓",
                f"{projected}笔晚到委托的买入成交已计入持仓，按各自计划卖出日卖出。", level="timeSensitive")


def _validate_local_execution_state_for_startup() -> dict[str, int]:
    """交易门禁放行前完整读取全部权威本地状态。

    券商意图对账PASS只说明SQLite与QMT一致；positions、盘前待确认、退出批次、
    买入POV任一文件损坏，同样可能造成重复委托或漏平仓。因此这些状态
    必须在打印“门禁通过”和启动任何交易线程之前全部可读。
    """

    positions = load_positions()
    pending_buys = load_pending_buys()
    exit_state = _load_exit_execution_state()
    pov_state = _pov_load_state()
    return {
        "positions": len(positions),
        "pending_buys": len(pending_buys),
        "exit_intents": len(exit_state.get("intents", [])),
        "pov_items": len(pov_state.get("items", [])),
    }


def wait_for_trade_recovery_gate() -> None:
    """恢复门禁未通过时fail-closed，不启动开仓、平仓或看门狗线程。"""

    log = logger()
    config = load_json_config(PROJECT_ROOT / "config" / "config.json")
    if not (
        config.get("broker_adapter_enabled")
        and config.get("qmt_enabled")
        and config.get("broker", {}).get("enabled")
    ):
        log.info("交易恢复门禁：QMT未启用，无实盘意图需恢复。")
        return

    round_no = 0
    while True:
        round_no += 1
        try:
            outcome = _recover_trade_execution_state_once()
            if outcome.status == "PASS":
                local_state = _validate_local_execution_state_for_startup()
                log.info(
                    "✅ 交易恢复门禁通过：待恢复%d笔，已对账%d笔，"
                    "仍在券商活跃%d笔，recovery_id=%s；"
                    "本地状态校验=持仓%d/待确认买单%d/退出意图%d/"
                    "POV条目%d。",
                    outcome.recoverable_count,
                    outcome.recovered_count,
                    outcome.active_count,
                    outcome.recovery_id,
                    local_state["positions"],
                    local_state["pending_buys"],
                    local_state["exit_intents"],
                    local_state["pov_items"],
                )
                return
            # 2026-12-03（用户要求：一笔下单出问题不能卡死整个程序）：核实不了的意图只隔离它自己——
            # 它仍是未终态，同一资金族（ACE/M/L）在核实前不会再买（统一下单入口的同族买单互斥），
            # 卖出不会多卖（QMT 引擎按可卖数量拦），其余交易照常启动；后台每30秒继续核实。
            _quarantine_unresolved_intents(outcome)
            local_state = _validate_local_execution_state_for_startup()
            log.warning(
                "⚠️ 交易恢复门禁放行（隔离%d笔核实不了的意图，其余交易照常）：待恢复%d笔，已对账%d笔，"
                "仍在券商活跃%d笔，recovery_id=%s；本地状态校验=持仓%d/待确认买单%d/退出意图%d/POV条目%d。",
                outcome.unresolved_count, outcome.recoverable_count, outcome.recovered_count,
                outcome.active_count, outcome.recovery_id, local_state["positions"],
                local_state["pending_buys"], local_state["exit_intents"],
                local_state["pov_items"],
            )
            return
        except Exception as exc:
            log.exception("交易恢复门禁第%d轮异常：%s", round_no, exc)
            write_broker_health("trade_recovery_error", error=exc, failure_count=round_no)
            write_heartbeat("trade_recovery_error")
            _notify_once_per(
                "trade_recovery_error",
                1800,
                "🛑 交易恢复异常",
                f"无法完成QMT仓位/委托/成交事务对账：{exc}。"
                "交易线程未启动，系统将继续重试。",
                level="critical",
                call=True,
            )
        time.sleep(30)



# 仅限制重新取价的等待时间，任何超前量都不能直接放行。按整批最多等待一次。
# 沪深行情快照每 3 秒一笔，时间戳最多比收到时间早约 3 秒。2026-12-23 实测最大 1.985 秒，原来的 2 秒没有余量。
QUOTE_RECHECK_MAX_SECONDS = 3.0


class _QuoteRecheck:
    """只记录待重取的代码和时间，不缓存可用于交易的价格。调用 wait 前必须退出 QMT 查询锁。"""

    def __init__(self, quotes, received, deadline):
        now = received.replace(tzinfo=BEIJING_TZ) if received.tzinfo is None else received.astimezone(BEIJING_TZ)
        self.received = now
        self.deadline = deadline
        self.until = now
        self.codes = []
        for code, quote in quotes.items():
            stamp = quote_timestamp(quote)
            if stamp is None or stamp.date() != now.date() or getattr(quote, "suspended", False):
                continue
            if 0 < (stamp - now).total_seconds() <= QUOTE_RECHECK_MAX_SECONDS and stamp.time() < deadline:
                self.codes.append(code)
                self.until = max(self.until, stamp)

    def wait(self):
        """睡眠只发生在第一次只读快照之后。时钟回拨、跨日或超出本轮截止时放弃重查。"""
        current = now_beijing()
        delay = (self.until - current).total_seconds()
        if current < self.received or current.date() != self.received.date() or current.time() >= self.deadline:
            return False
        logger().info("[行情超前复查] %s 最大超前%.3f秒，本轮只重新取价一次。",
                      "、".join(self.codes), (self.until - self.received).total_seconds())
        if delay > 0:
            time.sleep(delay)
        return self.in_window(now_beijing())

    def in_window(self, current):
        return self.until <= current and current.date() == self.received.date() and current.time() < self.deadline


def _read_pov_snapshot(read, deadline):
    """read 只读，返回 (报价字典, ...)。整组重取避免把旧资金、持仓或委托拼到新报价上。"""
    if isinstance(deadline, str):
        deadline = datetime.datetime.strptime(deadline, "%H:%M:%S").time()
    snapshot = read()
    check = _QuoteRecheck(snapshot[0], now_beijing(), deadline)
    if not check.codes:
        return snapshot
    if not check.wait():
        return ({},) + snapshot[1:]
    refreshed = read()
    received = now_beijing()
    if not check.in_window(received):
        return ({},) + refreshed[1:]
    # 不回用首次快照，不以时钟追上旧报价代替重取。仍超前、过时、错阶段等由原有门禁逐只拦截。
    quotes = dict(refreshed[0])
    for code in check.codes:
        if getattr(quotes.get(code), "suspended", False):
            logger().warning("[行情超前复查] %s 重取时已停牌，本轮不使用。", code)
            quotes.pop(code)
    return (quotes,) + refreshed[1:]


def buy_quote_stale_skip(
    path: str,
    ts_code: str,
    name: str,
    quote: Any,
    resume: str,
    item: dict[str, Any] | None = None,
    *,
    open_retry: bool = False,
) -> QuoteBlock | None:
    """按该股票的可信时间戳判断能否使用实时价买入。

    open_retry=True（ACE/M/L开盘补仓）：09:31前行情还停在当日09:25竞价快照时，返回retry_soon=True的拦截，
    不推送、不计跳过，由调用方几秒后重查（2026-12-18起）；时效标准不变，09:31起按原来的行情过时处理。
    """
    now = now_beijing()
    block = buy_quote_block(quote, now)
    if block is not None and open_retry and opening_auction_quote_pending(quote, now):
        if item is None or not item.get("open_quote_wait_logged"):
            stamp = quote_timestamp(quote)
            logger().info("[开盘行情待更新] %s %s %s 行情还停在开盘竞价快照（行情%s，检查%s），每%.0f秒重查，"
                          "最晚到%s；拿到连续竞价行情就照常挂单。", path, ts_code, name,
                          stamp.strftime("%H:%M:%S") if stamp else "?", now.strftime("%H:%M:%S"),
                          OPEN_QUOTE_RETRY_SECONDS, OPEN_QUOTE_WAIT_END.strftime("%H:%M:%S"))
            if item is not None:
                item["open_quote_wait_logged"] = True
        return QuoteBlock("开盘行情还停在竞价快照", block.age, retry_soon=True)
    if block is not None:
        # 单独解析两个字段，仅留诊断证据。禁止选较新的字段绕过原来的时效拦截。
        raw = getattr(quote, "raw", None)
        def stamp_text(key: str) -> str:
            if not isinstance(raw, dict) or key not in raw:
                return "缺失"
            parsed = quote_timestamp(SimpleNamespace(raw={key: raw[key]}))
            return parsed.strftime("%Y%m%d %H:%M:%S.%f")[:-3] if parsed else "无效"
        logger().info("[行情时间核对] %s %s time=%s timetag=%s 检查=%s",
                      path, ts_code, stamp_text("time"), stamp_text("timetag"),
                      now.strftime("%Y%m%d %H:%M:%S.%f")[:-3])
    if block is not None and block.detail == "行情时间晚于当前时间":
        stamp = quote_timestamp(quote)
        if stamp is not None:
            block = QuoteBlock("行情时间超前%.3f秒" % (stamp - now).total_seconds())
    if block is not None and block.detail == "行情时间未落在所需的交易阶段":
        stamp = quote_timestamp(quote)
        if stamp is not None and block.age is not None:
            detail = f"{block.detail}（行情{stamp:%H:%M:%S}，检查{now:%H:%M:%S}，落后{block.age:.1f}秒）"
            block = QuoteBlock(detail, block.age)
    return _record_buy_stale(path, ts_code, name, block, resume, item)


def _record_buy_stale(
    path: str,
    ts_code: str,
    name: str,
    block: QuoteBlock | None,
    resume: str,
    item: dict[str, Any] | None,
) -> QuoteBlock | None:
    """行情过时：记一条警告，当天每个(买入路径, 股票)第一次推送，item不为空时累计跳过次数和最长落后秒数（收口推送用）。"""
    if block is None:
        return None
    if item is not None:
        item["stale_skips"] = int(item.get("stale_skips", 0) or 0) + 1
        if block.age is None:
            item["stale_unverified"] = int(item.get("stale_unverified", 0) or 0) + 1
        else:
            item["stale_worst"] = round(max(float(item.get("stale_worst", 0.0) or 0.0), block.age), 1)
    who = ("%s %s" % (ts_code, name)).strip()
    logger().warning("⏸️ [%s] %s %s，不按旧价挂买单；%s。", path, who, block.detail, resume)
    reason = "行情过时" if block.age is not None else "行情时间待核实"
    if block.detail.startswith("行情时间超前"):
        reason = "行情时间超前"
    elif block.detail == "行情缺少有效时间戳":
        reason = "行情时间戳缺失或无效"
    _notify_once_per(
        "buy_stale_quote:%s:%s:%s:%s" % (today_beijing().strftime("%Y%m%d"), path, ts_code, reason),
        24 * 3600,
        "⏸️ %s，暂停买入" % reason,
        "%s %s：QMT%s，不按旧价挂买单；%s。今天同类异常不重复推送，"
        "收口推送里写跳过了几次。" % (path, who, block.detail, resume),
        level="timeSensitive",
    )
    return block

def stale_skip_text(item: dict[str, Any]) -> str:
    """收口推送里的一句：因行情过时跳过了几次；没跳过返回空串。"""
    count = int(item.get("stale_skips", 0) or 0)
    if count <= 0:
        return ""
    unverified = int(item.get("stale_unverified", 0) or 0)
    if unverified:
        return "其中%d次因行情时间异常没挂单（%d次无法确认有效时间）" % (count, unverified)
    return "其中%d次因行情过时（最长%.0f秒没更新）没挂单" % (count, float(item.get("stale_worst", 0.0) or 0.0))
