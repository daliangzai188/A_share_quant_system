"""候选公告凭据。只在启用凭据的宿主内阻断，离线回放显式传同一份时点凭据。"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re

from src.c_risk import BEIJING, FINAL_AT, NIGHT_AT
from src.portfolio_ace_m import ALL_LEGS

VERSION = "candidate-risk-1"
VALUE = "CandidateRisk"
PENDING = "候选公告核验待完成，暂不纳入开仓计划"
RED = "红色风险排除"
STOP = "091200"
CODE = re.compile(r"[0-9]{6}\.(SH|SZ|BJ)")


def encode(receipt):
    body = json.dumps(receipt, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("ascii")).hexdigest() + "|" + body


def decode(raw):
    if not isinstance(raw, str) or len(raw) > 250000:
        raise ValueError("凭据大小异常")
    digest, body = raw.split("|", 1)
    if hashlib.sha256(body.encode("ascii")).hexdigest() != digest:
        raise ValueError("凭据摘要不符")
    result = json.loads(body)
    if not isinstance(result, dict) or result.get("version") != VERSION:
        raise ValueError("凭据版本不符")
    return result


def _read():
    # 只有实盘宿主读注册表。模拟宿主明确返回 None；宿主存在但接口缺失则拒绝。
    try:
        import qn_host
    except ImportError:
        return None
    return qn_host.candidate_risk_feed()


def _date(value):
    day = str(value)[:-2] if str(value).endswith(".0") else str(value)
    if not re.fullmatch("[0-9]{8}", day):
        raise ValueError("日期无效")
    dt.date(int(day[:4]), int(day[4:6]), int(day[6:]))
    return day


def check(receipt, leg, code, signal, buy, stamp, preview=False):
    """只接受本轮、本次标的的凭据。收盘预估可用已完成的轮次，买入必须盘前终核。"""
    signal, buy = _date(signal), _date(buy)
    if (
        receipt["version"] != VERSION
        or signal >= buy
        or receipt["signal"] != signal
        or receipt["buy"] != buy
        or leg not in ALL_LEGS
        or not CODE.fullmatch(code)
    ):
        return PENDING
    checked = receipt["checked"]
    if not re.fullmatch("[0-9]{14}", checked):
        return PENDING
    _date(checked[:8])
    dt.time(int(checked[8:10]), int(checked[10:12]), int(checked[12:]))
    if not signal + "150000" <= checked <= stamp or checked >= buy + STOP or stamp[:8] > buy:
        return PENDING
    stage = "PREOPEN" if checked >= buy + FINAL_AT else ("NIGHT" if checked >= signal + NIGHT_AT else "CLOSE")
    if receipt["stage"] != stage:
        return PENDING
    reasons = receipt["red"].get(code, [])
    if not isinstance(reasons, list) or any(not isinstance(r, str) or not r for r in reasons):
        return PENDING
    if reasons:
        return RED + "，" + "、".join(reasons)
    if not preview and (stamp[:8] != buy or stage != "PREOPEN"):
        return PENDING
    covered = receipt["covered"].get(code, [])
    if not isinstance(covered, list) or leg not in covered:
        return PENDING
    return ""


def _stamp():
    return dt.datetime.now(BEIJING).strftime("%Y%m%d%H%M%S")


def candidate_reason(leg, code, signal, buy, preview=False):
    try:
        raw = _read()
        if raw is None:
            return ""
        return check(
            decode(raw), str(leg).strip().upper(), str(code).strip().upper(), signal, buy, _stamp(), preview
        )
    except (ValueError, TypeError, KeyError, AttributeError, OSError, OverflowError, RecursionError):
        return PENDING


def filter_m(signal, buy, preview=False):
    """仅改变本次可执行名单，原始信号和递补次序继续供更正与审计。"""
    if not signal or not signal.get("candidates"):
        return signal, []
    kept, notes = [], []
    for item in signal["candidates"]:
        code = item.get("ts_code", "")
        reason = candidate_reason("M", code, signal.get("signal_date"), buy, preview)
        if reason:
            notes.append(str(code) + " " + reason)
            if reason == PENDING:
                break  # 不可用未知的高顺位候选为低顺位递补创造机会。
        else:
            kept.append(item)
    if not notes:
        return signal, []
    if not kept:
        return None, notes
    return dict(signal, candidates=kept, ts_code=kept[0]["ts_code"], name=kept[0].get("name", "")), notes


def confirmed_exclusion(leg, code, signal, buy, expected):
    """供计划推送复核。候选阶段的预判不能代替当日终核，不改交易侧的保守阻断。"""
    try:
        raw = _read()
        if raw is None:
            return ""
        data = decode(raw)
        stamp = _stamp()
        if stamp[:8] == buy and data["stage"] == "PREOPEN":
            reason = check(data, leg, code, signal, buy, stamp)
            if expected == reason and reason.startswith(RED + "，"):
                article = (data.get("articles") or {}).get(code)
                link = (" https://pdf.dfcfw.com/pdf/H2_" + article + "_1.pdf"
                        if isinstance(article, str) and re.fullmatch(r"AN[0-9]{8,32}", article) else "")
                return reason + link
    except (ValueError, TypeError, KeyError, AttributeError, OSError, OverflowError, RecursionError):
        pass  # 无法确认时不发风险结论，交易端仍按原有凭据检查。
    return ""
