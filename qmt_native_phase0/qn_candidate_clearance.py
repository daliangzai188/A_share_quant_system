"""逐件核对候选风险的解除依据。只返回原公告及原原因的核销证据，不生成交易许可。"""
from __future__ import annotations

import calendar
import json
from pathlib import Path
import re

from qmt_native_phase0.qn_c_risk_evidence import AUDIT_OK, BJ, HISTORY_START, EvidenceError, _date, _need
from qmt_native_phase0.qn_candidate_rules import AUDIT, CASE, DISTRESS, EXIT, FALSE, NON_ISSUER, ST, clean
from qmt_native_phase0.qn_disclosures import available

KINDS = {"correction": FALSE, "court": DISTRESS, "audit": AUDIT, "warning": ST,
         "investigation": CASE, "listing": EXIT}
# 立案由原有 case_sources 按案号跟踪，其余事项按公告、风险类别分别跟踪。
ALL_REASONS = frozenset(KINDS.values())
REASONS = ALL_REASONS - {CASE}
CLEARED = "原事项已核销，见逐项解除依据"
DECISION = re.compile(
    r"(中国证券监督管理委员会(?:[\u4e00-\u9fa5]{2,6}监管局)?|[\u4e00-\u9fa5]{2,5}证监局|中国证监会)"
    r"(?:下发的|出具的|作出的|的)?《?行政处罚决定书》?\(?[〔【\[](20\d\d)[〕】\]](\d{1,6})号"
)
UNCERTAIN = re.compile("拟更正|未(?:能|完成|全部|完全)?更正|未完成|仍需|尚需|尚待|尚未|部分更正|无法更正|否认|另案|撤回|更正失败")
REOPENED = re.compile(r"撤销(?:本次|上述)?行政处罚决定|撤回(?:前述|原|上述)?(?:会计差错)?更正|"
                      r"决定继续调查|本案另行调查|恢复立案调查|本案尚未结案")
CORRECTIONS = ("会计差错", "整改报告", "撤销")


def _key(code, row):
    return code, row["art"], row["date"], row["title"]


REGISTER = Path(__file__).with_name("candidate_verified_disclosures.json")
_LOADED = {}


def verified():
    """登记文件更新后下一轮核验就生效，不用重启转发程序。新文件不完整（同步到一半、写错）时沿用上一份有效登记。"""
    stat = REGISTER.stat()
    key = str(REGISTER), stat.st_mtime_ns, stat.st_size
    if _LOADED.get("key") != key:
        try:
            _LOADED.update(index=_load_register(REGISTER), key=key)
        except (EvidenceError, ValueError, KeyError, TypeError, OSError):
            if "index" not in _LOADED:
                raise
    return _LOADED["index"]


def _load_register(path):
    """登记的是原件间的指向关系。没有交易日、候选名单、收益或以证券代码为键的开仓特例。"""
    index = {}
    for record in json.loads(path.read_text(encoding="utf-8")):
        code, kind = record["code"], record["kind"]
        reason = KINDS[kind]
        _need(re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", code) and record["note"]
              and record["sources"] and record["proof"], "解除依据不完整")
        for doc in record["sources"] + record["proof"]:
            _date(doc["date"])
            official = (reason == EXIT and doc in record["proof"]
                        and re.fullmatch(r"CN\d{10}", doc["id"])
                        and re.fullmatch("[a-f0-9]{64}", doc.get("pdf_sha256", "")))
            indexed = re.fullmatch(r"AN\d{8,32}", doc["id"]) and doc["id"][2:10] <= doc["date"]
            _need((indexed or official) and doc["title"], "解除文书身份不完整")
            if "text_sha256" in doc:
                _need(re.fullmatch("[a-f0-9]{64}", doc["text_sha256"]), "公告正文摘要无效")
        for doc in record["proof"]:
            _need("text_sha256" in doc or doc["id"].startswith("CN"), "未核验解除原文")
            if reason in (CASE, EXIT):
                _need(all(a["date"] < doc["date"] for a in record["sources"]), "终局必须晚于原公告")
        if record["lift"]:
            _date(record["lift"])
        else:
            _need(reason in (FALSE, CASE, EXIT), "缺少对应撤警生效日")
        for doc in record["sources"]:
            key = (code, doc["id"], doc["date"], doc["title"]), reason
            _need(key not in index, "解除文书重复")
            index[key] = record
    for record in index.values():
        required = record.get("requires_correction")
        if required:
            _need(record["kind"] in ("investigation", "listing") and required == record["proof"][0]["id"]
                  and (_doc_key(record["code"], record["proof"][0]), FALSE) in index,
                  "缺少对应处罚的财报更正依据")
    return index


def _doc_key(code, doc):
    return code, doc["id"], doc["date"], doc["title"]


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


def _periods(text):
    """区分半年报、季报和年度报告。保留未能完整解析的多期披露供人工核查。"""
    periods = set()
    for year, period in re.findall(r"((?:19|20)\d{2})年?(半年度报告|半年报|年度报告|年报|第?[一二三四]季度报告|[一二三四]季报)", text):
        part = period.lstrip("第")
        periods.add(year + ("H" if part.startswith("半") else part[0] if "季" in part else "Y"))
    return sorted(periods)


def record_decision(row, text):
    """新处罚只接受发行人确认收到的正式决定，匹配机关、年度和文号，不能仅用同一股票。"""
    title = row["title"].split(":", 1)[-1]
    body = clean(text)
    if not NON_ISSUER.search(title) and any(
            REOPENED.search(line) and not NON_ISSUER.search(line)
            and not re.search("如果|假设|可能|申请|请求|未撤|不会撤|不予|未决定|尚未决定|是否", line)
            for line in re.split("[。;！？]", title + "。" + body)):
        row["resolution_conflict"] = True
    if (row["actor"] != "公司" or FALSE not in row.get("facts", []) or NON_ISSUER.search(title)
            or "行政处罚决定书" not in title or re.search("事先|拟|更正|诉讼|复议|撤销", title)):
        return
    ref = _decision(body)
    if (ref and not NON_ISSUER.search(body[:450]) and "另案" not in body
            and re.search(r"(?:本公司|上市公司|公司)(?:于|近日|已|年|月|日|\d){0,22}收到.{0,65}行政处罚决定书", body)):
        row["penalty_id"] = list(ref)
        row["affected_periods"] = _periods(body)
        row["complex_periods"] = bool(re.search(
            r"\d{4}年?(?:至|到|、|及|和|与|—|-|~)\d{4}年|(?:季度报告|半年报|半年度报告|年度报告)[、和及](?!\d{4})", body))


def _matched(row, doc, text):
    title = doc["title"].split(":", 1)[-1]
    body = clean(text)
    if (not row.get("penalty_id") or NON_ISSUER.search(title) or UNCERTAIN.search(title + body)
            or re.search("申请|进展|事先告知|预告|董事会意见|独立意见|法律意见", title)
            or not re.search("会计差错更正|整改报告|撤销.*风险警示", title)
            or _decision(body) != tuple(row["penalty_id"])):
        return False
    affected = set(row.get("affected_periods", ()))
    mentioned = set(_periods(title + "。" + body))
    # 跨期、更正范围无法逐项核实或期间不符时，须走已核公告关系，不能由泛称“已更正”自动解禁。
    explicit_years = set(re.findall(r"((?:19|20)\d{2})年", title))
    if (row.get("complex_periods") or len(affected) != 1 or (mentioned and affected != mentioned)
            or (explicit_years and explicit_years != {p[:4] for p in affected})):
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
    """只核销已核到的原事项。复用原件时不能跨公告、跨案、跨有效期或覆盖冲突。"""
    code = record["code"]
    for doc in record["sources"] + record["proof"]:
        if doc["date"] >= today:
            return False
        for other in by_id.get(doc["id"], []):
            if (_key(other["code"], other) != _doc_key(code, doc)
                    or other["available_at"].replace("-", "")[:8] >= today):
                return False
            if (doc.get("text_sha256") and (other.get("body_checked") or other.get("text_sha256"))
                    and doc["text_sha256"] != other["text_sha256"]):
                return False
    lift = record["lift"]
    if lift and not (lift <= today and lift in info["effective_lifts"]):
        return False
    if record.get("requires_correction"):
        decision = record["proof"][0]
        correction = verified()[_doc_key(code, decision), FALSE]
        if (today < _anniversary(decision["date"]) or info["audit"]["disclosed"] <= decision["date"]
                or not _confirmed(correction, info, today, by_id)):
            return False
    return True


def _same_financial_decision(row, record, by_id):
    """收到同案正式处罚终结调查。财报失实仍独立拦截，不凭结案核销财报风险。"""
    if not row.get("case") or record.get("requires_correction") or record["lift"]:
        return False
    original = next(d for d in record["sources"] if d["id"] == row["art"])
    decision = record["proof"][0]
    return bool(row.get("text_sha256") and row["text_sha256"] == original.get("text_sha256") and any(
        doc.get("actor") == "公司" and doc.get("case") == row["case"]
        and doc.get("text_sha256") == decision["text_sha256"] and FALSE in doc.get("facts", ())
        for doc in by_id.get(decision["id"], ())
    ))


def apply(source, code, buy, observed, info, events, issues):
    """每轮从原事实重算。每个风险独立核销，解除一项不修改任何其他原因。"""
    for row in events:
        if row.pop("clearance", None) and row.get("history_reason") == CLEARED:
            row.pop("history_reason")
            if not row.get("closed_by"):
                row["active"] = row["level"]
    today = observed.astimezone(BJ).strftime("%Y%m%d")
    audit = info.get("audit") or {}
    if (info.get("active_st") is not False or info.get("pending_st") != ""
            or "effective_lifts" not in info
            or not audit.get("disclosed") or audit["disclosed"] >= today
            or info.get("identity_conflict")
            or any(s.startswith(("公告索引待核", "公告未核全", "年审资料不足", "当日非标准",
                                 "旧代码待核", "证券简称待核", "namechange ", "fina_audit ")) for s in issues)):
        return
    standard = audit.get("opinion") == AUDIT_OK
    by_id = {}
    for row in events:
        by_id.setdefault(row["art"], []).append(row)
    conflicts = [e for e in events if e["code"] == code and e.get("resolution_conflict")
                 and e["date"] <= today and e["available_at"].replace("-", "")[:8] <= today]
    pending = []
    for row in events:
        if (row["code"] != code or row["date"] >= today
                or row["available_at"].replace("-", "")[:8] >= today):
            continue
        for reason in ALL_REASONS.intersection(row.get("facts", ())):
            record = verified().get((_key(code, row), reason))
            if reason in (CASE, ST, EXIT, FALSE) and any(
                    e["date"] >= row["date"] and not (
                        e.get("case") and row.get("case") and e["case"] != row["case"])
                    for e in conflicts):
                if reason == CASE and row.get("closed_by"):
                    row.pop("closed_by")
                    row["active"] = row["level"]
                continue
            if record and any(d["id"] == row["art"] and d.get("text_sha256") for d in record["sources"]):
                # 新增的原文配对必须尊重本次取证结果，不用旧资料覆盖读取失败或主体冲突。
                if row.get("body_checked") is False or row.get("actor", "公司") != "公司":
                    continue
            if not standard and not (reason == CASE and record and _same_financial_decision(row, record, by_id)):
                continue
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
