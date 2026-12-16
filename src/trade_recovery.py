"""券商真实状态驱动的统一交易恢复。

恢复器只使用QMT当前返回的仓位、委托和成交，不依赖某个定时任务
是否曾经执行。无法唯一对应的意图保持 ``RECOVERY_REQUIRED``，上层必须
fail-closed，不允许猜测或重发。
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from src.market_rules import normalize_ts_code
from src.trade_intent_store import (
    ERROR_NOT_DELIVERED,
    STATUS_CANCELLED,
    STATUS_CANCEL_REQUESTED,
    STATUS_FILLED,
    STATUS_PARTIALLY_FILLED,
    STATUS_PREPARED,
    STATUS_RECOVERY_REQUIRED,
    STATUS_REJECTED,
    STATUS_SUBMITTED,
    STATUS_SUBMITTING,
    RECOVERABLE_STATUSES,
    TradeIntentStore,
)


# 2026-12-03（用户要求当天恢复交易）：提交结果未知、没有券商单号的买单，当天放行至少要等这么久。
# 单子真到了券商，几秒内就会出现在当日委托里（连被拒的单也在）；等30分钟再看同票无委托/成交/持仓，
# 足以说明没发出去。
SAME_DAY_UNKNOWN_BUY_RELEASE_SECONDS = 30 * 60

_ORDER_ID_FIELDS = ["order_id", "m_nOrderID", "order_sysid", "m_strOrderSysID"]
# 同一张委托在QMT里有几种编号：交易所合同号、QMT内部引用号等。2026-12-16 换版：下单时意图记的是
# 合同号；重启后QMT返回的这张单备注为空，引擎改用内部引用号当order_id，两边对不上，启动对账把
# 人工撤掉的止盈单误判成“核实不了”并隔离。对账一律按全部编号匹配。
_ORDER_ALIAS_FIELDS = ["order_id", "m_nOrderID", "order_sysid", "m_strOrderSysID", "m_strOrderRef"]
_CODE_FIELDS = ["ts_code", "stock_code", "m_strInstrumentID", "instrument_id"]
_SIDE_FIELDS = ["side", "order_type", "m_nOrderType", "entrust_bs", "direction"]
_ORDER_QTY_FIELDS = ["quantity", "order_volume", "m_nOrderVolume", "volume", "entrust_amount"]
_FILLED_QTY_FIELDS = ["filled_qty", "traded_volume", "m_nTradedVolume", "deal_volume"]
_PRICE_FIELDS = ["avg_price", "traded_price", "m_dTradedPrice", "deal_price", "price"]
_STATUS_FIELDS = ["status_code", "order_status", "m_nOrderStatus", "status"]
_REMARK_FIELDS = ["remark", "order_remark", "m_strOrderRemark", "strategy_remark"]


def _object_to_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, dict):
        return dict(value)
    if hasattr(value, "__dataclass_fields__"):
        return {
            name: getattr(value, name)
            for name in value.__dataclass_fields__
        }
    result: dict[str, Any] = {}
    for name in dir(value):
        if name.startswith("_"):
            continue
        try:
            item = getattr(value, name)
        except Exception:
            continue
        if not callable(item) and isinstance(
            item, (str, int, float, bool, list, tuple, dict, type(None))
        ):
            result[name] = item
    return result


def broker_order_aliases(raw: Mapping[str, Any]) -> list[str]:
    """一张委托/成交在QMT里的全部编号，按字段顺序去重；空值和0不算编号。"""

    aliases: list[str] = []
    for name in _ORDER_ALIAS_FIELDS:
        value = str(raw.get(name, "") or "").strip()
        if value and value != "0" and value not in aliases:
            aliases.append(value)
    return aliases


def _index_by_aliases(rows: Iterable[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    """按全部编号建索引；同一编号指向两张不同委托时该编号作废（宁可找不到也不认错）。"""

    index: dict[str, Mapping[str, Any]] = {}
    clashes: set[str] = set()
    for row in rows:
        aliases = list(row.get("order_ids") or [])
        if not aliases and str(row.get("order_id", "") or ""):
            aliases = [str(row["order_id"])]
        for alias in aliases:
            if alias in index and index[alias] is not row:
                clashes.add(alias)
            index[alias] = row
    for alias in clashes:
        index.pop(alias, None)
    return index


def _find_by_aliases(index: Mapping[str, Mapping[str, Any]], row: Mapping[str, Any]) -> Mapping[str, Any] | None:
    for alias in list(row.get("order_ids") or []) or [str(row.get("order_id", "") or "")]:
        if alias and alias in index:
            return index[alias]
    return None


def _first_present(data: Mapping[str, Any], names: Iterable[str], default: Any = None) -> Any:
    for name in names:
        if name not in data:
            continue
        value = data[name]
        if value is None or (isinstance(value, str) and value == ""):
            continue
        return value
    return default


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _normalize_code(value: Any) -> str:
    return normalize_ts_code(value)


def _normalize_side(value: Any) -> str:
    text = str(value or "").strip().upper()
    if text in {"23", "BUY", "B", "买入", "STOCK_BUY"}:
        return "BUY"
    if text in {"24", "SELL", "S", "卖出", "STOCK_SELL"}:
        return "SELL"
    return text


def normalize_broker_positions(values: Iterable[Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for raw_value in values or []:
        raw = _object_to_dict(raw_value)
        ts_code = _normalize_code(_first_present(raw, _CODE_FIELDS, ""))
        if not ts_code:
            continue
        result.append(
            {
                "snapshot_key": ts_code,
                "ts_code": ts_code,
                "volume": max(_to_int(_first_present(raw, ["volume", "m_nVolume", "total_volume"], 0)), 0),
                "can_use_volume": max(
                    _to_int(_first_present(raw, ["can_use_volume", "m_nCanUseVolume"], 0)), 0
                ),
                "cost_price": max(
                    _to_float(_first_present(raw, ["cost_price", "m_dOpenPrice", "open_price"], 0)), 0.0
                ),
                "market_value": max(
                    _to_float(_first_present(raw, ["market_value", "m_dMarketValue"], 0)), 0.0
                ),
            }
        )
    return sorted(result, key=lambda item: item["snapshot_key"])


def normalize_broker_orders(values: Iterable[Any]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for index, raw_value in enumerate(values or []):
        raw = _object_to_dict(raw_value)
        order_id = str(_first_present(raw, _ORDER_ID_FIELDS, "") or "").strip()
        ts_code = _normalize_code(_first_present(raw, _CODE_FIELDS, ""))
        if not order_id and not ts_code:
            continue
        result.append(
            {
                "snapshot_key": order_id or f"NO_ID_{index:08d}",
                "order_id": order_id,
                "order_ids": broker_order_aliases(raw),
                "execution_intent_id": str(raw.get("execution_intent_id", "") or ""),
                "ts_code": ts_code,
                "side": _normalize_side(_first_present(raw, _SIDE_FIELDS, "")),
                "order_qty": max(_to_int(_first_present(raw, _ORDER_QTY_FIELDS, 0)), 0),
                "filled_qty": max(_to_int(_first_present(raw, _FILLED_QTY_FIELDS, 0)), 0),
                "avg_price": max(_to_float(_first_present(raw, _PRICE_FIELDS, 0)), 0.0),
                "status_code": _to_int(_first_present(raw, _STATUS_FIELDS, -1), -1),
                "status_text": str(_first_present(raw, ["status_text", "order_status_text"], "") or ""),
                "remark": str(_first_present(raw, _REMARK_FIELDS, "") or "").strip(),
                "strategy_name": str(
                    _first_present(raw, ["strategy_name", "m_strStrategyName"], "") or ""
                ).strip(),
            }
        )
    return sorted(result, key=lambda item: item["snapshot_key"])


def normalize_broker_trades(values: Iterable[Any]) -> list[dict[str, Any]]:
    aggregates: dict[str, dict[str, Any]] = {}
    for index, raw_value in enumerate(values or []):
        raw = _object_to_dict(raw_value)
        order_id = str(_first_present(raw, _ORDER_ID_FIELDS, "") or "").strip()
        if not order_id:
            continue
        quantity = max(
            _to_int(_first_present(raw, ["traded_volume", "m_nVolume", "volume", "traded_qty"], 0)),
            0,
        )
        price = max(_to_float(_first_present(raw, ["traded_price", "m_dPrice", "price"], 0)), 0.0)
        item = aggregates.setdefault(
            order_id,
            {
                "snapshot_key": order_id,
                "order_id": order_id,
                "order_ids": [],
                "ts_code": _normalize_code(_first_present(raw, _CODE_FIELDS, "")),
                "side": _normalize_side(_first_present(raw, _SIDE_FIELDS, "")),
                "filled_qty": 0,
                "filled_amount": 0.0,
                "trade_count": 0,
                "last_trade_time": "",
            },
        )
        for alias in broker_order_aliases(raw):
            if alias not in item["order_ids"]:
                item["order_ids"].append(alias)
        if quantity > 0:
            item["filled_qty"] += quantity
            item["filled_amount"] += quantity * price
            item["trade_count"] += 1
        trade_time = str(
            _first_present(raw, ["traded_time", "m_strTradeTime", "trade_time", "m_nTradeTime"], "")
            or ""
        )
        if trade_time:
            item["last_trade_time"] = max(str(item["last_trade_time"]), trade_time)
    return sorted(aggregates.values(), key=lambda item: item["snapshot_key"])


@dataclass(frozen=True)
class RecoveryOutcome:
    status: str
    recovery_id: str
    snapshot_sha256: str
    recoverable_count: int
    recovered_count: int
    active_count: int
    unresolved_count: int
    unresolved: tuple[Mapping[str, Any], ...]


class TradeRecoveryCoordinator:
    """将一次QMT快照与所有未终态交易意图对账。"""

    def __init__(self, store: TradeIntentStore):
        self.store = store

    @staticmethod
    def is_cross_day_unknown_buy(intent: Mapping[str, Any], business_date: str) -> bool:
        intent_date = str(intent.get("business_date", "") or "").strip()
        return (
            len(intent_date) == 8
            and intent_date.isdigit()
            and intent_date < business_date
            and str(intent.get("side", "")).upper() == "BUY"
            and intent.get("status") == STATUS_RECOVERY_REQUIRED
            and not str(intent.get("broker_order_id", "") or "").strip()
            and int(intent.get("filled_qty", 0) or 0) == 0
        )

    def release_cross_day_unknown_buys(
        self,
        intent_ids: Iterable[str],
        *,
        account_fingerprint: str,
        business_date: str,
        broker_online: bool,
        positions: Iterable[Any],
        orders: Iterable[Any],
        trades: Iterable[Any],
    ) -> list[dict[str, Any]]:
        """盘中补做跨日失效核对，只释放在线且完整快照证明零成交的旧未知买单。"""
        if not broker_online or not all(isinstance(rows, (list, tuple)) for rows in (positions, orders, trades)):
            return []
        position_rows = normalize_broker_positions(positions)
        order_rows = normalize_broker_orders(orders)
        trade_rows = normalize_broker_trades(trades)
        # 无法识别来源股票的行不能用来证明“同票没有证据”。成交归一化会合并同一委托的多条成交。
        if (
            len(position_rows) != len(positions)
            or len(order_rows) != len(orders)
            or any(not row["ts_code"] for row in order_rows)
            or any(
                not _first_present(raw, _CODE_FIELDS, "") or not _first_present(raw, _ORDER_ID_FIELDS, "")
                for raw in map(_object_to_dict, trades)
            )
        ):
            return []
        released = []
        for intent_id in intent_ids:
            intent = self.store.get_intent(intent_id)
            if (
                not intent
                or intent.get("account_fingerprint") != account_fingerprint
                or not self.is_cross_day_unknown_buy(intent, business_date)
                or not self._is_expired_zero_fill_buy(
                    intent, business_date=business_date, positions=position_rows, orders=order_rows, trades=trade_rows,
                )
            ):
                continue
            released.append(self._cancel_expired_buy(intent, business_date))
        return released

    def _cancel_expired_buy(self, intent: Mapping[str, Any], business_date: str) -> dict[str, Any]:
        order_id = str(intent.get("broker_order_id", "") or "")
        same_day = str(intent["business_date"]) == business_date
        if order_id:
            reason = "跨日当日委托已失效：账本零成交且同票无持仓/当日委托/成交"
        elif same_day:
            reason = (
                "当日失效：提交结果未知且无券商单号，提交已超过%d分钟、券商在线，"
                "账本零成交且同票无持仓/当日委托/成交" % (SAME_DAY_UNKNOWN_BUY_RELEASE_SECONDS // 60)
            )
        else:
            reason = "跨日失效：提交结果未知且无券商单号，账本零成交且同票无持仓/当日委托/成交"
        return self.store.transition_intent(
            str(intent["intent_id"]),
            STATUS_CANCELLED,
            expected_statuses={str(intent["status"])},
            expected_version=int(intent["version"]),
            reason=reason,
            broker_order_id=order_id or None,
            # 当天启动确认未送达后仍观察晚到回报，但原调用方已经退出，同一来源键不再重发。
            error_code=ERROR_NOT_DELIVERED if same_day else None,
            metadata_patch={"caller_gave_up": True, "submit_gave_up": reason} if same_day else None,
        )

    @staticmethod
    def _is_expired_cross_day_sell(
        intent: Mapping[str, Any], *, business_date: str, positions: Iterable[Mapping[str, Any]],
    ) -> bool:
        intent_date = str(intent.get("business_date", "") or "").strip()
        current_date = str(business_date or "").strip()
        short_code = _normalize_code(intent.get("ts_code", "")).split(".")[0]
        if not (
            short_code
            and str(intent.get("side", "") or "").upper() == "SELL"
            and str(intent.get("status", "") or "") in RECOVERABLE_STATUSES
            and len(intent_date) == 8
            and intent_date.isdigit()
            and len(current_date) == 8
            and current_date.isdigit()
            and intent_date < current_date
        ):
            return False
        # 看到相同六位代码的持仓即保留（裸920开头可能被旧适配器补成.SH）。
        return not any(
            str(item.get("ts_code", "")).split(".")[0] == short_code and int(item.get("volume", 0) or 0) > 0
            for item in positions
        )

    def _cancel_expired_sell(self, intent: Mapping[str, Any], business_date: str) -> dict[str, Any]:
        reason = (
            "跨日卖单已失效：A股委托当日有效，%s的委托收盘即失效，券商该股已无持仓；"
            "卖出成交以券商成交为准另行补记" % intent.get("business_date", "")
        )
        status = str(intent["status"])
        intent_id = str(intent["intent_id"])
        if status not in {STATUS_SUBMITTED, STATUS_PARTIALLY_FILLED, STATUS_CANCEL_REQUESTED, STATUS_RECOVERY_REQUIRED}:
            intent = self.store.transition_intent(
                intent_id, STATUS_RECOVERY_REQUIRED, expected_statuses={status}, reason=reason,
            )
            status = STATUS_RECOVERY_REQUIRED
        return self.store.transition_intent(
            intent_id,
            STATUS_CANCELLED,
            expected_statuses={status},
            reason=reason,
            metadata_patch={"expired_cross_day": True, "expired_on": str(business_date), "fill_unknown": True},
        )

    @staticmethod
    def _order_matches_intent(order: Mapping[str, Any], intent: Mapping[str, Any]) -> bool:
        if str(order.get("ts_code", "")) != _normalize_code(intent.get("ts_code", "")):
            return False
        if str(order.get("side", "")) != str(intent.get("side", "")).upper():
            return False
        order_qty = int(order.get("order_qty", 0) or 0)
        if order_qty > 0 and order_qty != int(intent.get("target_qty", 0) or 0):
            return False
        # 内置QMT通过持久化标签还原唯一交易意图，避免相同备注的执行片互相认领。
        broker_intent_id = str(order.get("execution_intent_id", "") or "").strip()
        if broker_intent_id:
            return broker_intent_id == str(intent.get("intent_id", ""))
        expected_remark = str((intent.get("metadata") or {}).get("remark", "") or "").strip()
        actual_remark = str(order.get("remark", "") or "").strip()
        return bool(expected_remark and actual_remark and expected_remark == actual_remark)

    @staticmethod
    def _is_expired_zero_fill_buy(
        intent: Mapping[str, Any],
        *,
        business_date: str,
        positions: Iterable[Mapping[str, Any]],
        orders: Iterable[Mapping[str, Any]],
        trades: Iterable[Mapping[str, Any]],
        broker_online: bool = False,
        now_utc: dt.datetime | None = None,
    ) -> bool:
        """严格识别已经跨日失效、且无任何成交迹象的A股买入委托。

        A股普通当日委托不会跨交易日继续有效。QMT的 ``query_orders`` 和
        ``query_trades`` 通常只返回当日数据，因此昨日已请求撤单的零成交委托
        到次日会从快照消失。旧逻辑把这种正常终态永久留在恢复门禁中。

        只有同时具备已受理单号、账本零成交、日期确实跨日、同票无持仓、
        当日无同票委托/成交时才可安全归为 CANCELLED。任何一项存在歧义都继续
        fail-closed，不能用这条规则吞掉人工成交或真实持仓。

        2026-12-03（用户同意）：提交时超时、结果未知、没拿到券商单号的买单
        （已进入 RECOVERY_REQUIRED）同样适用。当天 09:20 券商交易服务器掉线，
        L 竞价单没到券商却没有单号，旧规则要求单号，恢复门禁就永远阻断，
        连次日持仓卖出也停。A股T+1：前一交易日真买到的股票，次日一定还在账户里，
        所以跨日后账本零成交、同票无持仓、当日无同票委托/成交，足以说明没买到。
        其余条件不变；没有单号时只认 RECOVERY_REQUIRED（提交中、已提交等状态
        先由本轮转成 RECOVERY_REQUIRED，下一轮再判）。

        2026-12-03（用户要求当天恢复交易）：没有单号、结果未知的买单，当天也可放行，
        另加两条：意图建立已满 ``SAME_DAY_UNKNOWN_BUY_RELEASE_SECONDS``（单子真到了
        券商，几秒内就会出现在当日委托里）；本轮查询时券商在线（``broker_online``，
        账户状态没有“登录失败”之类，掉线时券商快照可能是旧的）。同票无持仓、
        无当日委托/成交照旧要求。有单号的委托当天仍不放行（它确实到过券商）。
        """

        intent_date = str(intent.get("business_date", "") or "").strip()
        current_date = str(business_date or "").strip()
        ts_code = _normalize_code(intent.get("ts_code", ""))
        status = str(intent.get("status", "") or "")
        has_order_id = bool(str(intent.get("broker_order_id", "") or "").strip())
        if (
            str(intent.get("side", "") or "").upper() != "BUY"
            or status
            not in {STATUS_SUBMITTED, STATUS_CANCEL_REQUESTED, STATUS_RECOVERY_REQUIRED}
            or (not has_order_id and status != STATUS_RECOVERY_REQUIRED)
            or int(intent.get("filled_qty", 0) or 0) != 0
            or len(intent_date) != 8
            or len(current_date) != 8
            or not intent_date.isdigit()
            or not current_date.isdigit()
            or intent_date > current_date
            or not ts_code
        ):
            return False
        if intent_date == current_date and not (
            not has_order_id
            and broker_online
            and TradeRecoveryCoordinator._intent_age_seconds(intent, now_utc)
            >= SAME_DAY_UNKNOWN_BUY_RELEASE_SECONDS
        ):
            return False
        # 仅用于排除失效，看到相同六位代码即保留。裸 920 开头可能被旧适配器补成 .SH。
        short_code = ts_code.split(".")[0]
        if any(
            str(item.get("ts_code", "")).split(".")[0] == short_code and int(item.get("volume", 0) or 0) > 0
            for item in positions
        ):
            return False
        if any(str(item.get("ts_code", "")).split(".")[0] == short_code for item in orders):
            return False
        if any(str(item.get("ts_code", "")).split(".")[0] == short_code for item in trades):
            return False
        return True

    @staticmethod
    def _intent_age_seconds(intent: Mapping[str, Any], now_utc: dt.datetime | None) -> float:
        """意图建立到现在的秒数；created_at 缺失、读不了或带不了时区时返回 -1（按太新处理，不放行）。"""

        try:
            created = dt.datetime.fromisoformat(str(intent.get("created_at", "") or "").strip())
        except ValueError:
            return -1.0
        if created.tzinfo is None:
            return -1.0
        now = now_utc or dt.datetime.now(dt.timezone.utc)
        if now.tzinfo is None:
            return -1.0
        return (now - created).total_seconds()

    @staticmethod
    def _target_status(
        intent: Mapping[str, Any],
        order: Mapping[str, Any],
        trade: Mapping[str, Any] | None,
    ) -> tuple[str, int, float]:
        order_qty = max(int(order.get("filled_qty", 0) or 0), 0)
        order_amount = order_qty * max(float(order.get("avg_price", 0.0) or 0.0), 0.0)
        trade_qty = max(int((trade or {}).get("filled_qty", 0) or 0), 0)
        trade_amount = max(float((trade or {}).get("filled_amount", 0.0) or 0.0), 0.0)
        filled_qty = max(order_qty, trade_qty)
        filled_amount = trade_amount if trade_qty >= order_qty and trade_amount > 0 else order_amount
        target_qty = int(intent.get("target_qty", 0) or 0)
        status_code = int(order.get("status_code", -1) or -1)
        status_text = str(order.get("status_text", "") or "").upper()

        if filled_qty >= target_qty or status_code == 56 or any(
            marker in status_text for marker in ("已成", "FILLED", "ALL_TRADED")
        ):
            if filled_qty <= 0:
                # QMT偶尔先返回“已成”终态、稍后才补齐已成数量字段。终态已明确时
                # 订单目标量就是已成量，不能写成FILLED+0股导致持仓恢复失明。
                filled_qty = target_qty
                average_price = max(float(order.get("avg_price", 0.0) or 0.0), 0.0)
                if filled_amount <= 0 and average_price > 0:
                    filled_amount = filled_qty * average_price
            return STATUS_FILLED, min(filled_qty, target_qty), filled_amount
        if status_code in {53, 54} or any(
            marker in status_text for marker in ("已撤", "部撤", "CANCELLED", "CANCELED")
        ):
            return STATUS_CANCELLED, filled_qty, filled_amount
        if status_code == 57 or any(marker in status_text for marker in ("废单", "REJECTED")):
            return (STATUS_CANCELLED if filled_qty > 0 else STATUS_REJECTED), filled_qty, filled_amount
        current = str(intent.get("status", ""))
        if filled_qty > 0:
            return STATUS_PARTIALLY_FILLED, filled_qty, filled_amount
        if current == STATUS_CANCEL_REQUESTED:
            return STATUS_CANCEL_REQUESTED, 0, 0.0
        return STATUS_SUBMITTED, 0, 0.0

    def _apply_order_truth(
        self,
        intent: Mapping[str, Any],
        order: Mapping[str, Any],
        trade: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        intent_id = str(intent["intent_id"])
        current = self.store.get_intent(intent_id) or dict(intent)
        # 意图原来记的单号是这张委托的编号之一（合同号/内部引用号）时保留原单号，不改写成另一种编号。
        known_id = str(current.get("broker_order_id", "") or "")
        order_id = known_id if known_id and known_id in (order.get("order_ids") or []) else str(
            order.get("order_id", "") or ""
        )
        status = str(current["status"])
        if status in {STATUS_PREPARED, STATUS_SUBMITTING}:
            current = self.store.transition_intent(
                intent_id,
                STATUS_RECOVERY_REQUIRED,
                expected_statuses={status},
                reason="启动恢复已在券商找到对应委托",
                broker_order_id=order_id,
            )
        target, filled_qty, filled_amount = self._target_status(current, order, trade)
        current_status = str(current["status"])
        if current_status == STATUS_CANCEL_REQUESTED and target == STATUS_SUBMITTED:
            target = STATUS_CANCEL_REQUESTED
        elif current_status == STATUS_PARTIALLY_FILLED and target == STATUS_SUBMITTED:
            target = STATUS_PARTIALLY_FILLED
        return self.store.transition_intent(
            intent_id,
            target,
            expected_statuses={current_status},
            reason="QMT真实委托/成交恢复",
            broker_order_id=order_id,
            filled_qty=filled_qty,
            filled_amount=filled_amount,
        )

    def recover(
        self,
        *,
        daemon_boot_id: str,
        account_fingerprint: str,
        business_date: str,
        positions: Iterable[Any],
        orders: Iterable[Any],
        trades: Iterable[Any],
        broker_online: bool = False,
        now_utc: dt.datetime | None = None,
    ) -> RecoveryOutcome:
        """``broker_online``：本轮券商账户状态正常（没有“登录失败”之类），只用于没有单号的
        未知买单当天放行；默认 False，即只按跨日放行（2026-12-03）。"""
        recovery_id = self.store.start_recovery_run(daemon_boot_id)
        normalized_positions = normalize_broker_positions(positions)
        normalized_orders = normalize_broker_orders(orders)
        normalized_trades = normalize_broker_trades(trades)
        snapshot_sha256 = self.store.record_recovery_snapshot(
            recovery_id,
            positions=normalized_positions,
            orders=normalized_orders,
            trades=normalized_trades,
        )
        # 按全部编号（合同号、内部引用号）建索引，意图记的是哪种编号都能找到。
        order_by_id = _index_by_aliases(normalized_orders)
        trade_by_order = _index_by_aliases(normalized_trades)
        intents = self.store.list_recoverable_intents(
            account_fingerprint=account_fingerprint,
            business_date_on_or_before=business_date,
        )
        recovered = 0
        active = 0
        unresolved: list[dict[str, Any]] = []
        claimed_order_ids = self.store.list_claimed_broker_order_ids(
            account_fingerprint=account_fingerprint,
            business_date=business_date,
        )
        for original in intents:
            intent = self.store.get_intent(str(original["intent_id"])) or original
            # 跨日的卖单：A股委托只当天有效，收盘即失效；券商该股已无持仓时也没有归属疑问，不会再卖出
            # 任何东西。券商合同号可能跨日重复，所以先于按单号查今天的委托判断。2026-12-16 用户手动卖出后
            # 撤掉了系统止盈单，这类卖单意图每次重启都被隔离并推送“核实前不再买入”，误导为影响开仓。
            # 直接结案；卖出价由收盘核对按券商成交补记。券商仍有持仓的照旧隔离（卖单没有T+1证据）。
            if self._is_expired_cross_day_sell(
                intent, business_date=str(business_date), positions=normalized_positions
            ):
                self._cancel_expired_sell(intent, str(business_date))
                recovered += 1
                continue
            order_id = str(intent.get("broker_order_id", "") or "")
            order = order_by_id.get(order_id) if order_id else None
            if order is None and not order_id:
                matches = [
                    item for item in normalized_orders
                    if self._order_matches_intent(item, intent)
                    and str(item.get("order_id", "") or "") not in claimed_order_ids
                ]
                if len(matches) == 1:
                    order = matches[0]
                elif len(matches) > 1:
                    unresolved.append(
                        {
                            "intent_id": intent["intent_id"],
                            "ts_code": intent["ts_code"],
                            "reason": f"券商快照匹配到{len(matches)}张委托，无法唯一归属",
                        }
                    )
                    continue
            if order is not None:
                matched_order_id = str(order.get("order_id", "") or "")
                if matched_order_id:
                    claimed_order_ids.add(matched_order_id)
                recovered_row = self._apply_order_truth(
                    intent,
                    order,
                    _find_by_aliases(trade_by_order, order),
                )
                recovered += 1
                if str(recovered_row["status"]) not in {
                    STATUS_FILLED,
                    STATUS_CANCELLED,
                    STATUS_REJECTED,
                }:
                    active += 1
                continue

            trade = trade_by_order.get(order_id) if order_id else None
            if trade is not None and int(trade.get("filled_qty", 0) or 0) >= int(intent["target_qty"]):
                status = str(intent["status"])
                if status in {STATUS_PREPARED, STATUS_SUBMITTING}:
                    intent = self.store.transition_intent(
                        str(intent["intent_id"]),
                        STATUS_RECOVERY_REQUIRED,
                        expected_statuses={status},
                        reason="只找到券商成交回报，先进入恢复态",
                        broker_order_id=order_id,
                    )
                self.store.transition_intent(
                    str(intent["intent_id"]),
                    STATUS_FILLED,
                    expected_statuses={str(intent["status"])},
                    reason="QMT真实成交回报确认全成",
                    broker_order_id=order_id,
                    filled_qty=int(intent["target_qty"]),
                    filled_amount=float(trade.get("filled_amount", 0.0) or 0.0),
                )
                recovered += 1
                continue

            # 券商当日查询在次日不再返回昨日委托。已受理的昨日BUY只有在账本
            # 零成交、同票零持仓且当日同票也无任何委托/成交时，才能按当日单
            # 跨日失效归为撤单终态。这样既解除无意义的永久阻断，也不猜测持仓。
            if self._is_expired_zero_fill_buy(
                intent,
                business_date=business_date,
                positions=normalized_positions,
                orders=normalized_orders,
                trades=normalized_trades,
                broker_online=broker_online,
                now_utc=now_utc,
            ):
                self._cancel_expired_buy(intent, str(business_date))
                recovered += 1
                continue

            current_status = str(intent["status"])
            if current_status != STATUS_RECOVERY_REQUIRED:
                intent = self.store.transition_intent(
                    str(intent["intent_id"]),
                    STATUS_RECOVERY_REQUIRED,
                    expected_statuses={current_status},
                    reason="启动对账未在券商快照找到唯一委托/成交",
                    broker_order_id=order_id or None,
                )
            position = next(
                (
                    item for item in normalized_positions
                    if item["ts_code"] == _normalize_code(intent["ts_code"])
                ),
                None,
            )
            unresolved.append(
                {
                    "intent_id": intent["intent_id"],
                    "ts_code": intent["ts_code"],
                    "side": intent["side"],
                    "status": STATUS_RECOVERY_REQUIRED,
                    "broker_order_id": order_id,
                    "broker_position_volume": int((position or {}).get("volume", 0) or 0),
                    "reason": "无唯一券商委托/成交证据，持仓只作风险提示不猜测归属",
                }
            )

        status = "PASS" if not unresolved else "BLOCKED"
        details = {
            "business_date": business_date,
            "position_count": len(normalized_positions),
            "order_count": len(normalized_orders),
            "trade_count": len(normalized_trades),
            "active_count": active,
            "unresolved": unresolved,
        }
        self.store.finish_recovery_run(
            recovery_id,
            status=status,
            broker_snapshot_sha256=snapshot_sha256,
            recovered_count=recovered,
            unresolved_count=len(unresolved),
            details=details,
        )
        return RecoveryOutcome(
            status=status,
            recovery_id=recovery_id,
            snapshot_sha256=snapshot_sha256,
            recoverable_count=len(intents),
            recovered_count=recovered,
            active_count=active,
            unresolved_count=len(unresolved),
            unresolved=tuple(unresolved),
        )
