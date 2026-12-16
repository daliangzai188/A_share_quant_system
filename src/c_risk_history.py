"""仅供外部组合回放。历史档只记录当时可知的风险事实，不能给正在执行的计划放行。"""
from __future__ import annotations

import csv
import json
import re
from datetime import datetime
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


def replay_risks(config, root):
    if config.get("c_risk_enabled") is not True:
        return None
    result = {}
    with HISTORY.open(encoding="utf-8-sig", newline="") as stream:
        for row in csv.DictReader(stream):
            key = row["action_date"], row["ts_code"]
            if key in result or row["signal_date"] >= key[0]:
                raise ValueError("C历史风险重复或时间错误")
            result[key] = classification(row)
    for key, decision in archived_risks(root).items():
        if key in result and decision != result[key]:
            raise ValueError(f"C风险归档冲突 {key}")
        result[key] = decision
    return result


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
        if (row["version"] != "C1" or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", key[1])
                or not isinstance(row.get("reason"), str) or not row["reason"].strip()
                or any(datetime.strptime(v, "%Y%m%d").strftime("%Y%m%d") != v for v in (row["signal_date"], key[0]))
                or row["signal_date"] >= key[0]
                or path.stem != row["signal_date"] + "_" + key[1]
                or row["decision"] not in ("BLOCK", "LIMIT", "NORMAL", "UNKNOWN")):
            raise ValueError("C复核归档不合格")
        if row["decision"] != "UNKNOWN" and (
                row["facts"]["verified_date_limit"] != row["signal_date"]
                or classification(row["facts"]["flags"]) != row["decision"]):
            raise ValueError("C风险归档与证据不符")
        if key in result and row["decision"] != result[key]:
            raise ValueError(f"C风险归档冲突 {key}")
        result[key] = row["decision"]
    return result
