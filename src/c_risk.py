"""C 正式计划的风险凭据。内置端仅读取随收盘核对送达的内存数据。"""
from __future__ import annotations

import datetime
import json
import re
from pathlib import Path

from src.close_data_check import REFERENCE_PATH
from src.utils.config import get_project_root

REQUEST = "data/processed/c_risk_request.json"
# 旧版只有收盘结论，不能作为次日买入许可。
VERSION = "C2"
NIGHT_AT = "210000"
FINAL_AT = "083200"
STOP_AT = "084000"
BEIJING = datetime.timezone(datetime.timedelta(hours=8))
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


def review_stage(signal, buy, stamp):
    """北京时间，按本次真正开始查询的时刻分批。隔夜、周末不按自然日推算买入日。"""
    if not isinstance(stamp, str) or not re.fullmatch(r"[0-9]{14}", stamp):
        raise ValueError("C核验时间无效")
    _date(stamp[:8])
    datetime.time(int(stamp[8:10]), int(stamp[10:12]), int(stamp[12:]))
    if not signal + "150000" <= stamp < buy + STOP_AT:
        return ""
    if stamp >= buy + FINAL_AT:
        return "PREOPEN"
    return "NIGHT" if stamp >= signal + NIGHT_AT else "CLOSE"


def _bj_stamp():
    return datetime.datetime.now(BEIJING).strftime("%Y%m%d%H%M%S")


def c_risk_detail(orders, today_str, config, root=None, preview=False):
    """只有播报允许用盘前终核之前的结论。组合、下单、补仓和恢复默认需要本次终核。"""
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
        stamp = result.get("observed")
        stage = review_stage(req["signal_date"], req["planned_buy_date"], stamp)
        now = _bj_stamp()
        if not stage or stage != result.get("stage") or stamp > now:
            return "UNKNOWN", MISSING
        decision = result.get("decision")
        reason = result.get("reason")
        if decision != "BLOCK" and stage != "PREOPEN":
            if not preview or now >= req["planned_buy_date"] + FINAL_AT:
                return "UNKNOWN", "尚未收到本交易日盘前公告终核，暂停该股开仓"
            if stage == "CLOSE" and now >= req["signal_date"] + NIGHT_AT:
                return "UNKNOWN", "晚间公告复查尚未完成，暂停该股开仓"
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
