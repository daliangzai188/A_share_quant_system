"""从已核验的候选名单生成小型凭据，独立于行情凭据及 C 原有核验。"""

from __future__ import annotations

import datetime as dt
import json
import zlib

from qmt_native_phase0.qn_candidate_clearance import REASONS
from qmt_native_phase0.qn_candidate_rules import AUDIT, CASE, EXCLUDE, ST
from qmt_native_phase0.qn_c_risk_evidence import AUDIT_BLOCK
from qmt_native_phase0.qn_c_risk_evidence import BJ
from src.candidate_risk import CODE, VALUE, VERSION, encode
from src.c_risk import FINAL_AT, NIGHT_AT
from src.portfolio_ace_m import ALL_LEGS, EXIT_ONLY_LEGS, M_LEG, fund_family
from src.suspended_holding import slot_released


POSITIONS = "data/processed/positions.json"


def read_with_positions(read_snapshot, folder, required):
    try:
        return read_snapshot(str(folder), (required, POSITIONS))
    except (OSError, ValueError, KeyError, TypeError, zlib.error):
        # 持仓文件损坏不能拖累独立的信号。只读原文件，保持原核验范围。
        return read_snapshot(str(folder), (required,))


def held_at_close(saved, files, signal, stamp, buy="", suspended=None):
    """仅用已校验的收盘后持仓。快照无效时继续取证，绝不用“跳过”签发许可。

    停牌锁住、买入日 buy 已不占名额的旧仓不算持仓：这个策略当天还能开新仓，候选照常审核（2026-12-25）。
    """
    try:
        when = dt.datetime.fromisoformat(saved)
        when = when.astimezone(BJ) if when.tzinfo else when.replace(tzinfo=BJ)
        if when.strftime("%Y%m%d%H%M") < signal + "1505" or when > stamp:
            return {}
        rows = json.loads(files[POSITIONS])
        if not isinstance(rows, list):
            return {}
        held = {}
        for row in rows:
            if row["status"] not in ("open", "sell_pending"):
                continue
            leg, code = row["strategy_leg"], row["ts_code"]
            entered = str(row["buy_date"]).replace("-", "")
            if (leg not in ALL_LEGS + EXIT_ONLY_LEGS or not CODE.fullmatch(code)
                    or dt.datetime.strptime(entered, "%Y%m%d").strftime("%Y%m%d") != entered):
                return {}
            if entered <= signal and not slot_released(row, buy, suspended):
                held.setdefault(fund_family(leg), set()).add(code)
        return held
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return {}  # 日期或持仓记录不可靠时，按原名单核验。


def _prior_cases(old, prior, code):
    """只在旧报告能逐案还原依据时迁移。未知来源不能被另一份文书清除。"""
    if code in prior.get("case_sources", {}):
        return set(prior["case_sources"][code])
    stock = old.get("stocks", {}).get(code, {})
    return {e["art"] for e in stock.get("events", []) if CASE in e.get("red", [])} or {"unmatched"}


def _sources(stock, reason):
    """基本面与公告并存时，不能用一份公告抹去独立的证券状态或审计意见。"""
    data = stock.get("data", {})
    ids = {e["art"] for e in stock.get("events", []) if reason in e.get("red", [])}
    if reason == ST and (data.get("active_st") or data.get("pending_st")):
        ids.add("name_status")
    if reason == AUDIT and (data.get("audit") or {}).get("opinion") in AUDIT_BLOCK:
        ids.add("audit_status")
    return ids or {"unmatched"}


def _carry(red, ledger, alias, stock):
    """同日重试只扣除本轮有肯定证据的同一公告、同一原因。缺席或丢失证据不等于核销。"""
    for reason in list(ledger.get(alias, {})):
        ids = ledger[alias][reason]
        ids.difference_update(e["art"] for e in stock.get("events", [])
                              if e.get("code") == stock["code"] and e.get("clearance", {}).get(reason))
        if not ids:
            del ledger[alias][reason]
            red[alias] = [r for r in red[alias] if r != reason]
            if not red[alias]:
                del red[alias]
    for reason in REASONS.intersection(stock["red"]):
        ledger.setdefault(alias, {}).setdefault(reason, set()).update(_sources(stock, reason))


def failed(stock, code):
    """整次查询失败的原因。"""
    return [s for s in stock["issues"]
            if s.startswith(("本轮取证时间不足", "取证异常", "公告未核全", "公告索引待核 " + code))]


def blocked(stock, code):
    """报告的可用性与风险分开。整次查询失败，或立案、处罚、重整、退市警示的原文没读到，都没有本票凭据；其它资料不全只保留提示。"""
    return bool(failed(stock, code) or stock.get("unread"))


def carry_read(stocks, prior):
    """同一批次前面读到过的原文算读过：当时没有风险就不用再等，有风险的由 receipt 承接，不会丢。"""
    for code, stock in stocks.items():
        before = (prior.get("stocks") or {}).get(code) or {}
        read = {e["art"] for e in stock.get("events", []) if e.get("body_checked")} | set(before.get("read") or ())
        stock["read"] = sorted(read)
        stock["unread"] = {k: v for k, v in (stock.get("unread") or {}).items() if k not in read}


def receipt(report, old):
    signal, buy = report["signal"], report["buy"]
    end = dt.datetime.fromisoformat(report["checked_at"]).astimezone(BJ)
    prior = old.get("receipt") or {}
    red, cases, articles, ledger = {}, {}, {}, {}
    if (prior.get("version"), prior.get("signal"), prior.get("buy")) == (VERSION, signal, buy):
        # 同一批次已确认的风险不因重试、来源缺失、换股再换回而消失。新信号日重新判断。
        red = dict(prior["red"])
        cases = {k: _prior_cases(old, prior, k) for k, reasons in red.items() if CASE in reasons}
        for alias, reasons in red.items():
            previous = prior.get("risk_sources", {}).get(alias, {})
            for reason in REASONS.intersection(reasons):
                # 旧协议缺少逐项来源时保守保留，不能猜测先前是否另有一项。
                ledger.setdefault(alias, {})[reason] = set(previous.get(reason) or ["unmatched"])
    covered = {}
    for code, stock in report["stocks"].items():
        observed = dt.datetime.fromisoformat(stock["observed_at"])
        observed_at = observed.astimezone(BJ).strftime("%Y%m%d%H%M%S")
        start = {"CLOSE": signal + "150000", "NIGHT": signal + NIGHT_AT, "PREOPEN": buy + FINAL_AT}[
            report["stage"]
        ]
        if (
            (stock["signal"], stock["buy"], stock["code"]) != (signal, buy, code)
            or not CODE.fullmatch(code)
            or stock["legs"] != report["picks"][code]["legs"]
            or observed.tzinfo is None
            or observed > end
            or observed_at < start
        ):
            raise ValueError("候选核验批次或股票不符")
        risk = stock["red"]
        if not isinstance(risk, list) or any(reason not in EXCLUDE for reason in risk):
            raise ValueError("候选风险分类异常")
        aliases = set(stock["data"].get("aliases", [])) | {code}
        events = stock.get("events", [])
        resolved = {e["art"] for e in events if (e.get("closed_by") and not e.get("active"))
                    or CASE in e.get("clearance", {})}
        unresolved = {e["art"] for e in events if CASE in e.get("red", [])}
        source = max((e for e in events if set(e.get("red", [])) & set(risk)),
                     key=lambda e: e.get("available_at", ""), default=None)
        for alias in aliases:
            if not CODE.fullmatch(alias):
                raise ValueError("股票别名错误")
            _carry(red, ledger, alias, stock)
            # 立案仍需逐案核销，财报更正不会消除新的立案。
            if alias in cases and resolved:
                cases[alias].difference_update(resolved)
                if not cases[alias]:
                    del cases[alias]
                    red[alias] = [item for item in red[alias] if item != CASE]
                    if not red[alias]:
                        del red[alias]
            if CASE in risk:
                cases.setdefault(alias, set()).update(unresolved or {"unmatched"})
            if source:
                articles[alias] = source["art"]
            if risk:
                red[alias] = sorted(set(red.get(alias, [])) | set(risk))
        if blocked(stock, code):
            continue
        legs = {M_LEG if leg.startswith("M递补") else leg for leg in stock["legs"]}
        covered[code] = sorted(legs.intersection(ALL_LEGS) - set(report["missing"]))
    for code, stock in report["stocks"].items():
        if code in red:
            stock["red"] = red[code]
    return dict(
        version=VERSION,
        signal=signal,
        buy=buy,
        stage=report["stage"],
        checked=end.strftime("%Y%m%d%H%M%S"),
        covered=covered,
        red=red,
        articles=articles,
        risk_sources={k: {r: sorted(ids) for r, ids in v.items()} for k, v in ledger.items() if v},
        case_sources={k: sorted(ids) for k, ids in cases.items()},
    )


def publish(value):
    import winreg

    raw = encode(value)
    if len(raw) > 250000:
        raise ValueError("候选凭据过长")
    with winreg.CreateKeyEx(
        winreg.HKEY_CURRENT_USER, r"Software\A_System\QmtNative", 0, winreg.KEY_SET_VALUE
    ) as key:
        winreg.SetValueEx(key, VALUE, 0, winreg.REG_SZ, raw)
