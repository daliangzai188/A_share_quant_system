"""C 正式计划的风险凭据。内置端仅读取随收盘核对送达的内存数据。"""
from __future__ import annotations

import datetime
import json
import re
from pathlib import Path

from src.close_data_check import REFERENCE_PATH
from src.utils.config import get_project_root

REQUEST = "data/processed/c_risk_request.json"
VERSION = "C1"
KNOWN = ("BLOCK", "NORMAL", "LIMIT")
MISSING = "公告风险依据缺失、过期或与候选不符，暂停该股开仓"


def _row(orders):
    if isinstance(orders, dict):
        return orders
    if orders is None or not len(orders):
        return {}
    if len(orders) != 1:
        raise ValueError("C风控只接受唯一首选")
    return orders.iloc[0].to_dict()


def _date(value):
    day = str(value)
    if day.endswith(".0"):
        day = day[:-2]
    if not re.fullmatch(r"[0-9]{8}", day):
        raise ValueError("日期格式错误")
    datetime.date(int(day[:4]), int(day[4:6]), int(day[6:]))
    return day


def request_for(orders, action):
    row = _row(orders)
    if str(row.get("strategy_leg", row.get("strategy", ""))).strip().upper() != "C":
        return {}
    code = str(row.get("ts_code", "")).strip().upper()
    if not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", code):
        raise ValueError("C代码不完整")
    signal, buy = _date(row.get("signal_date")), _date(action)
    if signal >= buy or _date(row.get("planned_order_date", buy)) != buy:
        raise ValueError("C计划日期不符")
    return dict(version=VERSION, code=code, signal_date=signal, planned_buy_date=buy)


def save_request(root, orders, signal, config):
    """留给既有收盘快照。A 或空计划重算时撤回先前请求。"""
    if config.get("c_risk_enabled") is not True:
        return
    row = _row(orders)
    req = request_for(row, row.get("planned_order_date"))
    if req and req["signal_date"] != signal:
        raise ValueError("C候选信号日冲突")
    path = Path(root) / REQUEST
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(req, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def _load(root, rel):
    value = json.loads((Path(root) / rel).read_text(encoding="utf-8"))
    return value if isinstance(value, dict) else {}


def c_risk_detail(orders, today_str, config, root=None):
    if config.get("c_risk_enabled", config.get("trade_mode") == "live") is False:
        return "NORMAL", ""
    root = root or get_project_root()
    try:
        req = request_for(orders, today_str)
        if not req:
            return "NORMAL", ""
        if config.get("c_risk_enabled") is not True or _load(root, REQUEST) != req:
            return "UNKNOWN", MISSING
        ref = _load(root, REFERENCE_PATH)
        if str(ref.get("signal_date")) != req["signal_date"]:
            return "UNKNOWN", MISSING
        result = ref.get("c_risk", {})
        if not isinstance(result, dict) or any(result.get(k) != v for k, v in req.items()):
            return "UNKNOWN", MISSING
        decision = result.get("decision")
        reason = result.get("reason")
        if decision in KNOWN and isinstance(reason, str) and reason.strip():
            return decision, reason[:180]
        return "UNKNOWN", MISSING
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return "UNKNOWN", MISSING


def c_risk_for_order(orders, today_str, config):
    return c_risk_detail(orders, today_str, config)[0]


def blocked_c_code(today_str, config):
    if not config.get("c_risk_enabled"):
        return ""
    try:
        req = _load(get_project_root(), REQUEST)
        if req.get("planned_buy_date") != today_str:
            return ""
        row = dict(strategy_leg="C", signal_date=req.get("signal_date"), ts_code=req.get("code"))
        if c_risk_for_order(row, today_str, config) in ("BLOCK", "UNKNOWN"):
            return str(req.get("code") or "")
    except (OSError, ValueError, TypeError):
        return ""
    return ""
