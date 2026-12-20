"""逐件核对候选风险的解除依据。只返回原公告及原原因的核销证据，不生成交易许可。"""
from __future__ import annotations

import calendar
from functools import lru_cache
import json
from pathlib import Path
import re

from qmt_native_phase0.qn_c_risk_evidence import AUDIT_OK, BJ, HISTORY_START, _date, _need
from qmt_native_phase0.qn_candidate_rules import AUDIT, DISTRESS, FALSE, NON_ISSUER, ST, clean
from qmt_native_phase0.qn_disclosures import available

KINDS = {"correction": FALSE, "court": DISTRESS, "audit": AUDIT, "warning": ST}
REASONS = frozenset(KINDS.values())
DECISION = re.compile(
    r"(中国证券监督管理委员会(?:[\u4e00-\u9fa5]{2,6}监管局)?|[\u4e00-\u9fa5]{2,5}证监局|中国证监会)"
    r"(?:下发的|出具的|作出的|的)?《?行政处罚决定书》?\(?[〔【\[](20\d\d)[〕】\]](\d{1,6})号"
)
UNCERTAIN = re.compile("拟更正|未(?:能|完成|全部|完全)?更正|未完成|仍需|尚需|尚待|尚未|部分更正|无法更正|否认|另案|撤回|更正失败")
CORRECTIONS = ("会计差错", "整改报告", "撤销")


def _key(code, row):
    return code, row["art"], row["date"], row["title"]


@lru_cache(maxsize=1)
def verified():
    """登记的是原件间的指向关系。没有交易日、候选名单、收益或以证券代码为键的开仓特例。"""
    path = Path(__file__).with_name("candidate_verified_disclosures.json")
    index = {}
    for record in json.loads(path.read_text(encoding="utf-8")):
        code, kind = record["code"], record["kind"]
        reason = KINDS[kind]
        _need(re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", code) and record["note"]
              and record["sources"] and record["proof"], "解除依据不完整")
        for doc in record["sources"] + record["proof"]:
            _date(doc["date"])
            _need(re.fullmatch(r"AN\d{8,32}", doc["id"]) and doc["id"][2:10] <= doc["date"]
                  and doc["title"], "解除文书身份不完整")
        for doc in record["proof"]:
            _need(re.fullmatch("[a-f0-9]{64}", doc["text_sha256"]), "未核验解除原文")
        if record["lift"]:
            _date(record["lift"])
        else:
            _need(reason == FALSE, "缺少对应撤警生效日")
        for doc in record["sources"]:
            key = (code, doc["id"], doc["date"], doc["title"]), reason
            _need(key not in index, "解除文书重复")
            index[key] = record
    return index


def name_history(names, today):
    """保留完整已知撤警日期。不能用未来生效的更名或无起点记录的普通简称解除警示。"""
    rows = {}
    for row in names:
        if row["ann_date"] > today or row["start_date"] > today:
            continue
        _need(row["start_date"] not in rows, "简称冲突")
        rows[row["start_date"]] = bool(re.search(r"ST|退市|退$|^PT", row["name"].upper())
                                      or row.get("change_reason") in ("退市整理期", "高风险警示"))
    _need(rows, "无有效证券简称")
    dates = sorted(rows)
    return [b for a, b in zip(dates, dates[1:]) if rows[a] and not rows[b]]


def _anniversary(day):
    date = _date(day)
    year = date.year + 1
    return date.replace(year=year, day=min(date.day, calendar.monthrange(year, date.month)[1])).strftime("%Y%m%d")


def _decision(text):
    ids = set(DECISION.findall(clean(text)))
    if len(ids) == 1:
        return next(iter(ids))
    return None


def record_decision(row, text):
    """新处罚只接受发行人确认收到的正式决定，匹配机关、年度和文号，不能仅用同一股票。"""
    title = row["title"].split(":", 1)[-1]
    if (row["actor"] != "公司" or FALSE not in row.get("facts", []) or NON_ISSUER.search(title)
            or "行政处罚决定书" not in title or re.search("事先|拟|更正|诉讼|复议|撤销", title)):
        return
    body = clean(text)
    ref = _decision(body)
    if (ref and not NON_ISSUER.search(body[:450]) and "另案" not in body
            and re.search(r"(?:本公司|上市公司|公司)(?:于|近日|已|年|月|日|\d){0,22}收到.{0,65}行政处罚决定书", body)):
        row["penalty_id"] = list(ref)


def _matched(row, doc, text):
    title = doc["title"].split(":", 1)[-1]
    body = clean(text)
    if (not row.get("penalty_id") or NON_ISSUER.search(title) or UNCERTAIN.search(title + body)
            or re.search("申请|进展|事先告知|预告|董事会意见|独立意见|法律意见", title)
            or not re.search("会计差错更正|整改报告|撤销.*风险警示", title)
            or _decision(body) != tuple(row["penalty_id"])):
        return False
    # 不跨段拼接文号、整改意向和不同年度的会计调整。
    for line in re.split("[。;！？]", body):
        if (_decision(line) and not NON_ISSUER.search(line)
                and not re.search("如果|假如|倘若|若公司|是否|预计|计划|拟于|未按|未予|未对|尚待|仍在|仅对部分", line)
                and re.search(r"根据|针对|按照|依据", line)
                and re.search(r"(?:本公司|公司|本行)已(?:完成|实施|对|按|根据).{0,70}"
                              r"(?:上述|该|相关|前期).{0,28}(?:会计差错更正|财务报表更正).{0,12}追溯调整", line)):
            return True
    return False


def _new_proofs(source, code, buy, observed, aliases, rows, issues):
    """只在存在已届期、能识别正式文号的新处罚时补查。查不到则继续拦截。"""
    result = {}
    try:
        docs = {}
        for word in CORRECTIONS:
            for art, doc in source.notices(code, HISTORY_START, buy, word).items():
                if art != doc["art"] or (art in docs and docs[art] != doc):
                    issues.append("同案更正公告索引冲突")
                    return {}
                docs[art] = doc
        today = observed.astimezone(BJ).strftime("%Y%m%d")
        for doc in sorted(docs.values(), key=lambda x: x["date"], reverse=True):
            at = available(doc, observed)
            if not at or max(doc["date"], at.replace("-", "")[:8]) >= today:
                continue
            eligible = [r for r in rows if r["date"] < doc["date"] and r["art"] not in result]
            if not eligible or not re.search("会计差错更正|整改报告|撤销.*风险警示", doc["title"]):
                continue
            missing = []
            text, _ = source.evidence_text(doc, observed, aliases, missing)
            if missing or not text:
                issues.extend(missing)
                continue
            for row in eligible:
                if _matched(row, doc, text):
                    result[row["art"]] = dict(id=doc["art"], date=doc["date"], title=doc["title"])
    except (KeyError, ValueError, TypeError, AttributeError, OSError):
        issues.append("同案更正依据未核全")
        return {}
    return result


def _confirmed(record, info, today, by_id):
    """已有人工逐份核验的原件仍按当时披露和生效日裁剪。索引冲突不能用旧记录覆盖。"""
    for doc in record["proof"]:
        if doc["date"] >= today:
            return False
        for other in by_id.get(doc["id"], []):
            if ((other["code"], other["date"], other["title"]) != (record["code"], doc["date"], doc["title"])
                    or other["available_at"].replace("-", "")[:8] >= today):
                return False
    lift = record["lift"]
    return not lift or (lift <= today and lift in info["effective_lifts"])


def apply(source, code, buy, observed, info, events, issues):
    """每轮从原事实重算。每个风险独立核销，解除一项不修改任何其他原因。"""
    for row in events:
        row.pop("clearance", None)
    today = observed.astimezone(BJ).strftime("%Y%m%d")
    audit = info.get("audit") or {}
    if (info.get("active_st") is not False or info.get("pending_st") != ""
            or "effective_lifts" not in info or audit.get("opinion") != AUDIT_OK
            or not audit.get("disclosed") or audit["disclosed"] >= today
            or info.get("identity_conflict")
            or any(s.startswith(("公告索引待核", "公告未核全", "年审资料不足", "当日非标准",
                                 "旧代码待核", "证券简称待核", "namechange ", "fina_audit ")) for s in issues)):
        return
    by_id = {}
    for row in events:
        by_id.setdefault(row["art"], []).append(row)
    pending = []
    for row in events:
        if (row["code"] != code or row["date"] >= today
                or row["available_at"].replace("-", "")[:8] >= today):
            continue
        for reason in REASONS.intersection(row.get("facts", ())):
            record = verified().get((_key(code, row), reason))
            if reason == FALSE:
                if _anniversary(row["date"]) > today or audit["disclosed"] <= row["date"]:
                    continue
                if not record and row.get("penalty_id"):
                    pending.append(row)
            if record and _confirmed(record, info, today, by_id):
                row.setdefault("clearance", {})[reason] = dict(
                    documents=[d["id"] for d in record["proof"]], audit=audit["disclosed"],
                    lift=record["lift"], basis=record["note"])
    if not pending or not source:
        return
    proofs = _new_proofs(source, code, buy, observed, info["aliases"], pending, issues)
    for row in pending:
        doc = proofs.get(row["art"])
        if doc:
            row.setdefault("clearance", {})[FALSE] = dict(
                documents=[doc["id"]], audit=audit["disclosed"], published=doc["date"],
                basis="发行人同机关、同文号的财报更正和追溯调整")
