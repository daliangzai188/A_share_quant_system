"""从已核验的候选名单生成小型凭据，独立于行情凭据及 C 原有核验。"""

from __future__ import annotations

import datetime as dt

from qmt_native_phase0.qn_candidate_rules import EXCLUDE
from qmt_native_phase0.qn_c_risk_evidence import BJ
from src.candidate_risk import CODE, VALUE, VERSION, encode
from src.c_risk import FINAL_AT, NIGHT_AT
from src.portfolio_ace_m import ALL_LEGS, M_LEG


def receipt(report, old):
    signal, buy = report["signal"], report["buy"]
    end = dt.datetime.fromisoformat(report["checked_at"]).astimezone(BJ)
    prior = old.get("receipt") or {}
    red = {}
    if (prior.get("version"), prior.get("signal"), prior.get("buy")) == (VERSION, signal, buy):
        # 同一批次已确认的风险不因重试、来源缺失、换股再换回而消失。新信号日重新判断。
        red = dict(prior["red"])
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
        for alias in aliases:
            if not CODE.fullmatch(alias):
                raise ValueError("股票别名错误")
            if risk:
                red[alias] = sorted(set(red.get(alias, [])) | set(risk))
        # 报告的可用性与风险分开。部分资料不全保留提示，整次查询失败则没有本票凭据。
        if any(
            s.startswith(("本轮取证时间不足", "取证异常", "公告未核全", "公告索引待核 " + code))
            for s in stock["issues"]
        ):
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
