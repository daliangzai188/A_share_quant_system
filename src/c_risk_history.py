"""仅供外部组合回放。历史档只记录当时可知的风险事实，不能给正在执行的计划放行。"""
from __future__ import annotations

import csv
import json
import re
from datetime import datetime, timedelta

from src.c_risk import VERSION, review_stage
from pathlib import Path

HISTORY = Path(__file__).resolve().parents[1] / "data/reference/c_risk_history.csv"


def classification(row):
    pending, warning, reorg, adverse, fraud, years, st, halt = (
        int(row[key]) for key in ("unresolved", "warning", "reorganization", "adverse",
                                  "financial", "clean_years", "former_st", "long_halt"))
    if years < 0 or any(v not in (0, 1) for v in (pending, warning, reorg, adverse, fraud, st, halt)):
        raise ValueError("C历史风险字段无效")
    if str(row["unknown"]) not in ("0", "1") or str(row["announced_halt"]) not in ("0", "1"):
        raise ValueError("C停牌或待核标记无效")
    if pending or warning or reorg or adverse or str(row["announced_halt"]) == "1" or (fraud and years < 2):
        return "BLOCK"
    if str(row["unknown"]) == "1":
        return "UNKNOWN"
    return "LIMIT" if fraud or st or halt else "NORMAL"


def frozen_history():
    """逐条复核过的冻结历史。其中的待核是 C2 盘前终核规则在当时的结果，不属于证据缺失。"""
    result = {}
    with HISTORY.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            key = row["action_date"], row["ts_code"]
            if key in result or row["signal_date"] >= key[0]:
                raise ValueError("C历史风险重复或时间错误")
            result[key] = classification(row)
    return result


def evidence_gaps(days, plans, risks):
    """实盘日 C 首选缺少有效凭据的日期。冻结历史已逐条复核，其中的待核不重复报警，回放照样不买。"""
    frozen = frozen_history()
    gaps = []
    for day in days:
        first = (plans.get(day) or [None])[0]
        if not first or first["strategy_leg"] != "C":
            continue
        key = day, str(first["ts_code"])
        if key not in frozen and risks.get(key, "UNKNOWN") == "UNKNOWN":
            gaps.append(day)
    return gaps


def replay_risks(config, root):
    if config.get("c_risk_enabled") is not True:
        return None
    result = frozen_history()
    for key, decision in archived_risks(root).items():
        if key in result and decision != result[key]:
            raise ValueError(f"C风险归档冲突 {key}")
        result[key] = decision
    return result


def _observed_time(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() != timedelta(hours=8):
        raise ValueError("C核验时区错误")
    return stamp


def _check_facts(row):
    """检查实际查公告的时间和证据，禁止把收盘凭据的完成时间改成盘前。"""
    facts = row["facts"]
    observed = _observed_time(facts["observed_at"])
    checked = _observed_time(row["checked_at"])
    stamp = observed.strftime("%Y%m%d%H%M%S")
    signal, buy = row["signal_date"], row["planned_buy_date"]
    stage = review_stage(signal, buy, stamp)
    if (not stage or stage != row["stage"] or observed > checked
            or stage != review_stage(signal, buy, checked.strftime("%Y%m%d%H%M%S"))
            or facts["verified_date_limit"] != signal or facts["notice_through"] != buy
            or not isinstance(facts.get("fresh_events"), list)
            or any(_observed_time(e["available_at"]) > observed for e in facts["fresh_events"])):
        raise ValueError("C公告核验时间或日期不符")
    return classification(facts["flags"])


def checked_decision(row):
    """归档、发布、对账用同一判定。之前明确排除或限仓的依据只能收紧。"""
    if row["version"] != VERSION:
        raise ValueError("C风险凭据版本无效")
    prior = row.get("prior")
    floor = "NORMAL"
    if prior is not None:
        if (any(prior[k] != row[k] for k in ("version", "code", "signal_date", "planned_buy_date"))
                or prior.get("prior") is not None or prior["decision"] not in ("BLOCK", "LIMIT")
                or _check_facts(prior) != prior["decision"]
                or _observed_time(prior["checked_at"]) > _observed_time(row["checked_at"])):
            raise ValueError("C公告前序证据无效")
        floor = prior["decision"]
    if row["decision"] == "UNKNOWN" and not row["facts"]:
        return "UNKNOWN"
    actual = _check_facts(row)
    if actual != "UNKNOWN" and (floor == "BLOCK" or (actual == "NORMAL" and floor == "LIMIT")):
        actual = floor
    if actual != row["decision"]:
        raise ValueError("C风险判定和核验证据冲突")
    return actual


def archived_risks(root):
    """仅包含本版投入使用后生成的核验凭据，历史研究档不参与真实对账。"""
    result = {}
    if root is None:
        return result
    for path in sorted((Path(root) / "reports/c_risk").glob("????????_??????.??.json")):
        row = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(row, dict):
            raise ValueError("C复核归档格式错误")
        key = row["planned_buy_date"], row["code"]
        if (row["version"] not in ("C1", VERSION) or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", key[1])
                or not isinstance(row.get("reason"), str) or not row["reason"].strip()
                or any(datetime.strptime(v, "%Y%m%d").strftime("%Y%m%d") != v for v in (row["signal_date"], key[0]))
                or row["signal_date"] >= key[0]
                or path.stem != row["signal_date"] + "_" + key[1]
                or row["decision"] not in ("BLOCK", "LIMIT", "NORMAL", "UNKNOWN")):
            raise ValueError("C复核归档不合格")
        if row["version"] == VERSION:
            decision = checked_decision(row)
            if row["stage"] != "PREOPEN" and decision != "BLOCK":
                decision = "UNKNOWN"
        elif row["decision"] != "UNKNOWN" and (
                row["facts"]["verified_date_limit"] != row["signal_date"]
                or classification(row["facts"]["flags"]) != row["decision"]):
            raise ValueError("C风险归档与证据不符")
        else:
            decision = row["decision"]  # C1 仅复查历史，交易端不接受。
        if key in result and decision != result[key]:
            raise ValueError(f"C风险归档冲突 {key}")
        result[key] = decision
    return result
