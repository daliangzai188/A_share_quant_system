"""候选公告的只读事件记录。独立于交易使用的 C2 凭据，不能生成买卖许可。"""
from __future__ import annotations

import re
import unicodedata

from qmt_native_phase0.qn_c_risk_evidence import (
    BJ, EvidenceError, _date, _index_time, _need,
)

LEVELS = ("留档", "关注", "待复核", "高风险")
CASE = re.compile(r"证监立案字[〔\[（(【]?(\d{3,24})[〕\]）)】]?号")
PARTIES = (
    ("股东或实控人", re.compile("股东|实际控制人|实控人|持股人")),
    ("董监高或任职人", re.compile("董事|董监|董秘|监事|高管|高级管理|前任|总经理|财务总监|财务负责人|独董")),
    ("子公司或关联方", re.compile("子公司|参股|关联方")),
    ("中介机构", re.compile("审计机构|会计师事务所|保荐机构|律师事务所")),
)
ISSUER = re.compile(r"(?<!子)公司(?:及|和|与|、)|(?:以及|及|与|和|、)(?:本|上市)?公司(?:收|被|及)|^关于(?:本|上市)?公司(?:收到|被)")
CASE_TITLE = re.compile(r"立案|调查通知|行政处罚|结案|撤销案件|终止调查|不予处罚")
HARM = re.compile(r"财务造假|虚增(?:收入|利润|营业)|虚构(?:收入|业务)|(?:年度报告|年报|财务指标|定期报告).{0,15}虚假记载")
# 同一原始立案号在两份发行人公告正文中明确出现。不同转载编号仍需独立匹配。
# https://static.cninfo.com.cn/finalpage/2025-04-30/1223450067.PDF
VERIFIED = {
    "AN202501191642338209": ("300437.SZ", "20250120", "清水源:关于公司收到中国证券监督管理委员会立案告知书的公告",
                             "0122025003"),
    "AN202504301665205521": ("300437.SZ", "20250430", "清水源:关于收到中国证券监督管理委员会《结案告知书》的公告",
                             "0122025003"),
}


def available(row, observed):
    """未来落款的公告可能昨晚已公开。绝不用仅有落款日期的当日记录解除告警。"""
    _date(row["date"])
    _need(observed.tzinfo is not None, "缺少核验时区")
    times = [_index_time(row[key]) for key in ("indexed", "displayed") if row.get(key)]
    if not times:
        _need(row["date"] < observed.astimezone(BJ).strftime("%Y%m%d"), "当日公告缺可靠发布时间")
        return row["date"]
    when = max(times)
    return when.isoformat() if when <= observed else ""


def subject(t):
    if re.search("诉讼|执行立案|执行结案|仲裁|反规避|反倾销|公安局|检察院|报案|刑事立案|保险理赔", t):
        return "其他案件"
    if re.search("非本公司|非公司事项", t):
        return "他方"
    if not ISSUER.search(t):
        for name, pattern in PARTIES:
            if pattern.search(t):
                return name
    if re.search("有关当事人|相关人员|相关当事人", t) and not ISSUER.search(t):
        return "主体待核"
    return "公司"


def case_subject(t, body):
    """笼统的收件标题可能是转述他人收件。只取正文中明确的收件人语句。"""
    who = subject(t)
    if who != "公司" or not body:
        return who
    text = body[:1600]
    found = set()
    for name, pattern in PARTIES:
        if re.search(r"(?:" + pattern.pattern + r")[^。；，]{0,18}?(?:收到|被)[^。；]{0,80}?"
                     r"(?:立案告知书|结案告知书|结案通知书|立案调查|行政处罚决定书)", text):
            found.add(name)
    if not found:
        return who
    if ISSUER.search(t) or re.search(r"(?:本公司|上市公司|公司)[于近日\d年月]{0,16}收到[^。；]{0,38}?"
                                     r"(?:立案告知书|结案告知书|结案通知书|行政处罚决定书)", text):
        return "主体待核"
    return next(iter(found)) if len(found) == 1 else "主体待核"


def classify(title, body="", fact=""):
    """只生成复核线索，正文里的法定免责套话不作财务造假证据。"""
    t = title.split(":", 1)[-1]
    who = subject(t)
    # 有独立原文核验的事实优先，处罚结论与对应立案结案分开记录。
    known = {"REPORT_MISSTATEMENT": ("财报失实处罚", 3), "OTHER_DECISION": ("其他处罚", 1),
             "GOING": ("持续经营风险", 2), "REORG_WARNING": ("重整与风险警示", 3),
             "AUDIT_REVIEWED": ("审计事项已核", 0)}
    if fact == "THIRD_PARTY":
        return "他方" if who == "公司" else who, "他方事项", 0
    if fact in known:
        return ("公司", *known[fact])
    if re.search("风险警示|终止上市|退市|实施.{0,4}ST", t, re.I) and (
            "股票" in t or not re.search("债券|转债|公司债|基金|子公司", t)):
        if re.search("撤销|取消|撤消", t) and not re.search("申请|未获|不予|继续实施|叠加|同时实施", t):
            if re.search("停牌|停复牌", t):
                return "公司", "停复牌日期待核", 2
            return "公司", "解除警示", 0
        if re.search("不会|不存在|无需|未触及|不涉及|是否|申请撤销", t) and "继续实施" not in t:
            return "公司", "警示进展待核", 1
        planned = re.search("可能|或将|风险提示|存在.*风险", t) is not None
        return "公司", "可能实施警示或退市" if planned else "警示或退市公告", 2 if planned else 3
    if re.search("停牌|复牌", t) and ("股票" in t or not re.search("转债|债券|转股|基金|公司债", t)):
        if re.search("停牌前|盘中临时|不需停牌|不停牌|不涉及|不申请|不予|无需停牌", t):
            return "公司", "停牌相关说明", 0
        if "停复牌" in t or ("复牌" in t and re.search("继续停牌|申请停牌|再次停牌", t)):
            return "公司", "停复牌日期待核", 2
        if "复牌" in t and not re.search("无法复牌|未复牌|延期复牌", t):
            return "公司", "复牌公告", 0
        return "公司", "股票停牌公告", 3
    if CASE_TITLE.search(t):
        who = case_subject(t, body)
        if re.search("未被立案|未收到.*立案|不存在.*立案|是否.*立案|不予立案", t):
            return who, "否认或问询", 0
        if who != "公司":
            if who == "主体待核":
                return who, "主体或事由待核", 2
            return who, who + "事项", 1
        if re.search("公安|法院|海关|税务|生态环境|市场监督|消防|安全生产|应急管理局", t + body[:450]) and not re.search(
                "证监立案字|中国证券监督管理委员会", t + body[:450]):
            return "其他案件", "其他机关事项", 1
        if re.search("未.{0,3}结案|尚未.*终止调查|拟结案|申请.*(?:结案|撤销案件|终止调查)|是否结案", t):
            return who, "结案进展待核", 2
        if re.search("结案|终止调查|撤销案件|不予处罚|免于处罚", t):
            return who, "结案", 0
        if re.search("整改|改正", t):
            return who, "整改", 1
        if re.search("事先告知|处罚预告", t):
            return who, "处罚预告", 2
        if "处罚" in t and "决定" in t:
            claim = re.sub(r"(?:没有|不存在|无)虚假记载", "", body)
            if HARM.search(claim) and re.search("证监会|证券监督管理委员会|监管局", claim):
                return who, "财报处罚线索待核", 3
            return who, "处罚决定待核", 2
        if re.search("立案|调查通知", t):
            if not (re.search("证监会|证券监督管理委员会|证监立案字", t + body[:850]) or ISSUER.search(t)):
                return "主体待核", "立案性质待核", 2
            return who, "立案", 2
        return who, "处罚事项待核", 2
    if who != "公司" and not re.search("公司被债权人|申请公司重整", t):
        return None
    if re.search("整改|责令改正", t):
        return who, "整改", 1
    if re.search("影响.*消除|重整计划执行完毕|终结重整|不予受理|撤回.*申请", t):
        return who, "整改或重整进展", 0
    if re.search("财务造假|财报虚假|虚假记载|破产|重整|持续经营.*不确定|无法按期披露|无法在法定期限", t):
        return "公司", "财务或持续经营风险待核", 2
    if re.search("无法表示意见|否定意见|非标.*审计|审计.*非标|(?<!无)保留意见", t):
        return who, "审计公告待核", 2
    if re.search("存在.*资金占用|涉及.*资金占用|违规担保|占用资金.*整改|会计差错|追溯调整|业绩预告修正|"
                 "收到.*监管函|债务逾期|银行账户.*冻结", t) and not re.search(
            "不存在|无违规|解除|消除|已归还|完成整改|尚未发现|股份冻结", t):
        return who, "财务异常线索", 1
    return None


def event(code, rec, at, body="", fact="", reference=""):
    title, art = rec["title"], rec["art"]
    clean = re.sub(r"\s+", "", unicodedata.normalize("NFKC", body))
    values = classify(title, clean, fact)
    if not values:
        return None
    actor, kind, level = values
    ids = set(CASE.findall(clean))
    if reference:
        ids.add(reference)
    if len(ids) != 1 or actor != "公司":
        ids.clear()
    case = next(iter(ids), "")
    if kind == "结案":
        if re.search("尚未结案|尚未收到.{0,20}结案|未终止调查", clean) or (
                not reference and not re.search("结案告知书|结案通知书|决定终止调查|终止调查决定书|撤销案件决定书", title)):
            kind, level = "结案进展待核", 2
        elif not case:
            level = 1
    return dict(art=art, title=title, date=rec["date"], available_at=at, actor=actor, kind=kind,
                case=case, level=level, source="https://pdf.dfcfw.com/pdf/H2_" + art + "_1.pdf",
                verified=bool(fact or reference), body_checked=bool(body), code=code)


def resolve(events):
    """只有同公司同一证监立案号的明确结案才能结束该案。其他决定、整改、复牌都不能冲销它。"""
    rows = sorted(events, key=lambda v: (v["available_at"].replace("-", ""), v["art"]))
    for row in rows:
        row["active"] = row["level"]
        if row["kind"] != "立案" or not row["case"]:
            continue
        for later in rows:
            if (later["kind"] == "结案" and later["actor"] == "公司"
                    and later["code"] == row["code"] and later["case"] == row["case"]
                    and later["available_at"].replace("-", "")[:8] > row["available_at"].replace("-", "")[:8]):
                row.update(active=0, closed_by=later["art"])
                break
    return rows
