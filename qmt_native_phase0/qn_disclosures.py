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
            "股票" in t or not re.search("债券|转债|公司债|可交换债|基金|子公司", t)):
        if re.search("撤销|取消|撤消", t) and not re.search("尚未|未撤销|无法撤销|申请|未获|不予|继续实施|叠加|同时实施|仍实施|变更为|新增|暨实施", t):
            if re.search("停牌|停复牌", t):
                return "公司", "停复牌日期待核", 2
            return "公司", "解除警示", 0
        if re.search("不会|不存在|无需|未触及|不涉及|是否|申请撤销", t) and not re.search("继续实施|不予|叠加|同时实施|新增|暨实施", t):
            return "公司", "警示进展待核", 1
        planned = re.search("可能|或将|风险提示|存在.*风险", t) is not None
        return "公司", "可能实施警示或退市" if planned else "警示或退市公告", 2 if planned else 3
    if re.search("停牌|复牌", t) and ("股票" in t or not re.search("转债|债券|转股|基金|公司债|可交换债", t)):
        if re.search("停牌前|盘中临时|不需停牌|不停牌|不涉及|不申请|不予|无需停牌", t):
            return "公司", "停牌相关说明", 0
        if "停复牌" in t or ("复牌" in t and re.search("继续停牌|申请停牌|再次停牌", t)):
            return "公司", "停复牌日期待核", 2
        if "复牌" in t and not re.search("无法复牌|未复牌|延期复牌", t):
            return "公司", "复牌公告", 0
        return "公司", "股票停牌公告", 3
    if CASE_TITLE.search(t):
        who = case_subject(t, body)
        if (re.search("未被立案|未收到.*立案|不存在.*立案|是否.*立案|不予立案|未受到.*行政处罚|不存在.*行政处罚", t)
                and not re.search("已被立案|仍被立案|暨收到|同时收到", t)):
            return who, "否认或问询", 0
        if who != "公司":
            if who == "主体待核":
                return who, "主体或事由待核", 2
            return who, who + "事项", 1
        if re.search("公安|法院|海关|税务|生态环境|市场监督|消防|安全生产|应急管理局", t + body[:450]) and not re.search(
                "证监立案字|中国证券监督管理委员会", t + body[:450]):
            return "其他案件", "其他机关事项", 1
        if re.search("未.{0,3}结案|尚未.*终止调查|拟结案|申请.*(?:结案|撤销案件|终止调查)|是否结案|未收到.*结案", t):
            return who, "结案进展待核", 2
        if re.search("立案告知书|新立案|被立案调查", t) and re.search("结案|终止调查|撤销案件", t):
            return who, "立案与结案并列待核", 2
        if re.search("结案|终止调查|撤销案件|不予处罚|免于处罚", t):
            return who, "结案", 0
        if re.search("整改|改正", t) and not re.search("立案告知书|处罚决定书|事先告知", t):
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
    if re.search("非标|审计", t) and re.search("消除情况|影响已消除|影响消除|事项消除|因素.*消除", t) and not re.search(
            "未消除|未能消除|尚未|仍未|无法消除|未完全消除|无法表示意见|否定意见", t):
        return who, "旧审计事项消除说明", 0
    if who != "公司" and not re.search("公司被债权人|申请公司重整", t):
        return None
    if re.search("整改|责令改正", t) and not re.search("无法表示意见|否定意见", t):
        return who, "整改", 1
    if re.search("影响.*消除|重整计划执行完毕|终结重整|不予受理|撤回.*申请", t) and not re.search("未消除|未能消除|尚未|仍未|无法消除|未完全消除", t):
        return who, "整改或重整进展", 0
    if re.search("财务造假|财报虚假|虚假记载|破产|重整|持续经营.*不确定|无法按期披露|无法在法定期限", t) and not re.search(
            "不存在财务造假|未发现虚假记载|没有虚假记载|不存在虚假记载", t):
        return "公司", "财务或持续经营风险待核", 2
    if re.search("无法表示意见|否定意见|非标.*审计|审计.*非标|(?<!无)保留意见", t):
        return who, "审计公告待核", 2
    if re.search("存在.*资金占用|涉及.*资金占用|违规担保|占用资金.*整改|会计差错|追溯调整|业绩预告修正|"
                 "收到.*监管函|债务逾期|银行账户.*冻结", t) and not re.search(
            "不存在|无违规|解除|消除|已归还|完成整改|尚未发现|股份冻结", t):
        return who, "财务异常线索", 1
    return None


# 逐份核实的共同立案与公司结案文书。必须同时命中两个公告指纹、可见时点和发行人。
# 2024-074 第1、2页对照 2024-070，证监立案字0272024004、0272024005。
# https://static.cninfo.com.cn/finalpage/2024-12-27/1222165275.PDF
# 2021-063 对照 2018-081，沪调查通字2018-2-026、027。结案只针对公司。
# https://pdf.dfcfw.com/pdf/H2_AN202107091502761216_1.pdf
CHECKED_CLOSURES = {
    # 评级机构转述 2022-080，决定书引用同一披露及证监立案字0102022017号。财报处罚仍单独判断。
    ("000700.SZ", "AN202211291580654265", "20221129", "模塑科技:中诚信国际关于关注江南模塑科技股份有限公司收到中国证监会立案告知书的公告"):
        ("000700.SZ", "AN202301021581628641", "20230103", "模塑科技:江南模塑科技股份有限公司关于收到行政处罚决定书的公告"),
    ("300518.SZ", "AN202412201641379289", "20241220", "新迅达:关于公司及实际控制人收到中国证券监督管理委员会《立案告知书》的公告"):
        ("300518.SZ", "AN202412271641452538", "20241227", "新迅达:关于公司及实际控制人收到《行政处罚决定书》的公告"),
    ("300004.SZ", "AN201806281160161743", "20180628", "南风股份:关于公司及杨子善收到中国证监会立案调查通知的公告"):
        ("300004.SZ", "AN202107091502761216", "20210709", "南风股份:关于公司收到中国证监会结案通知书的公告"),
}
OLD_CASE = re.compile(r"([京津沪渝冀豫云辽黑湘皖鲁新苏浙赣鄂桂甘晋蒙陕吉闽贵粤青藏川宁琼深]调查通字[0-9]{4}-[0-9]+-[0-9]+)号")


def _identity(row):
    return tuple(row[k] for k in ("code", "art", "date", "title"))


def _case_proof(title, body, actor, kind):
    """正文独立核对。多号联案必须整组相同，且受决定约束的人明确包括上市公司。"""
    t = title.split(":", 1)[-1]
    ids = sorted(set(CASE.findall(body)) | set(OLD_CASE.findall(body)))
    if not ids or subject(t) != "公司" or re.search("另案|子公司|仅对股东|其他案件|分案", body):
        return [], False
    joint = bool(re.search(r"公司(?:及|与|和).{0,18}收到", t))
    if len(ids) > 1 and not joint and kind != "结案":
        return [], False
    if kind == "立案" or (joint and "立案" in t and "处罚" not in t):
        return ids, False
    if re.search("尚未结案|未终止调查|尚未.{0,12}终结|未收到.{0,12}结案|拟结案|拟终结|尚无结论", body):
        return [], False
    if kind == "结案" and actor == "公司" and not joint:
        return ids, bool(re.search("公司.{0,40}收到.{0,65}结案通知书", body) and
                         re.search("对.{1,20}不予行政处罚[,，]本案结案", body))
    if (not re.search("行政处罚决定书", t) or re.search("事先|预告|进展|拟处罚|撤销|更正|复议|诉讼", t)
            or not re.search("中国证券监督管理委员会|证监会|证监局", body)
            or not re.search("本案(?:现)?已调查[、,，]?(?:办理|审理)终结", body)
            or not re.search("公司.{0,45}收到.{0,80}行政处罚决定书", body)
            or not re.search("对(?:本公司|上市公司|公司|[^。;；]{2,20}股份有限公司)(?:给予|责令|处以|予以|警告|作出|,|，)", body)):
        return [], False
    return ids, True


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
    ambiguous = (re.search("股东|实控人|实际控制人|董事|高管|子公司", clean)
                 and re.search("分别收到|分别被|另案|各自收到", clean))
    if len(ids) != 1 or actor != "公司" or (not reference and ambiguous):
        ids.clear()
    case = next(iter(ids), "")
    if kind == "结案":
        if re.search("尚未结案|尚未收到.{0,20}结案|未终止调查", clean) or (
                not reference and not re.search("结案告知书|结案通知书|决定终止调查|终止调查决定书|撤销案件决定书", title)):
            kind, level = "结案进展待核", 2
        elif not case:
            level = 1
    group, conclusive = _case_proof(title, clean, actor, kind) if CASE_TITLE.search(title) else ([], False)
    # 联合公告正文中出现另一名当事人并不推翻明确写出的对公司立案决定。
    if (kind == "主体或事由待核" and group and ISSUER.search(title)
            and re.search(r"(?:中国证监会|中国证券监督管理委员会)决定对(?:本公司|上市公司|公司)"
                          r"(?:(?:及|和|与).{1,28})?立案[。，,；;]", clean)):
        actor, kind = "公司", "立案"
    return dict(art=art, title=title, date=rec["date"], available_at=at, actor=actor, kind=kind,
                investigation_ids=group, final_decision=conclusive,
                case=case, level=level, source="https://pdf.dfcfw.com/pdf/H2_" + art + "_1.pdf",
                verified=bool(fact or reference), body_checked=bool(body), code=code)


def resolve(events):
    """公司同案终结只消除本次立案，处罚本身的财报风险等事实继续独立核验。"""
    rows = sorted(events, key=lambda v: (v["available_at"].replace("-", ""), v["art"]))
    for row in rows:
        row["active"] = row["level"]
        known = CHECKED_CLOSURES.get(_identity(row))
        if row["kind"] != "立案" and not (row["kind"] == "主体或事由待核" and "立案" in row["title"]):
            continue
        for later in rows:
            if (later["code"] != row["code"] or later["art"] == row["art"]
                    or later["available_at"].replace("-", "")[:8] <= row["available_at"].replace("-", "")[:8]):
                continue
            matched = (row["case"] and later["kind"] == "结案" and later["actor"] == "公司"
                       and later["level"] == 0 and later["case"] == row["case"])
            explicit = (row.get("investigation_ids") and later.get("final_decision")
                        and row["investigation_ids"] == later.get("investigation_ids"))
            if (matched or explicit or (known and known == _identity(later)
                                        and later["kind"] not in ("结案进展待核", "处罚预告"))):
                row.update(active=0, closed_by=later["art"])
                break
    return rows


def annual_update(title):
    """只给年报本身的延期、年度预告修正加年度标签。"""
    t = title.split(":", 1)[-1]
    if re.search("问询|回复|答复|工作函|说明会|未延期|无需延期|取消延期|不涉及延期|未修正|不延期", t):
        return None
    revision = re.search(r"(?<!半)年度业绩(?:快报暨业绩)?预告.{0,6}(?:修正|更正|修订)", t)
    delayed = re.search(r"(?:延期|延迟|推迟).{0,14}(?:(?<!半)年度报告|(?<!半)年报)|"
                        r"(?:(?<!半)年度报告|(?<!半)年报).{0,18}(?:延期|延迟|推迟)", t)
    if not (revision or delayed):
        return None
    years = set(re.findall(r"(\d{4})年?(?:年度报告|年报|年度业绩)", t))
    return ("年度业绩预告修正" if revision else "年报延期披露",
            next(iter(years)) if len(years) == 1 else None)


def observations(title):
    """返回独立线索，不能覆盖同一公告中的警示、停牌或案件结论。"""
    t = title.split(":", 1)[-1]
    if re.search("股票交易异常波动|严重异常波动|异常波动风险提示|股价异常波动", t) and not re.search(
            "不存在异常|未发生异常|不属于异常|债券交易|转债交易", t):
        yield "异动公告", 0
    if re.search("停产|停工|停业|停止生产|停顿|停滞|停止营业|许可证.*(?:吊销|到期)", t) and not re.search(
            "未停产|不停产|无需停产|不存在.*停产|恢复生产|恢复营业|全面复工|全面复产|换证|停产影响已消除", t):
        yield "停产或经营中断待核", 2 if re.search("持续|继续|重要|主要|风险提示|吊销", t) else 1
    if re.search("配股发行公告|配股提示性公告|配股说明书|换股吸收合并|主动终止上市", t) and not re.search(
            "终止配股|取消|暂缓|终止.*合并|撤回|债券", t):
        yield "配股或退出事项，核实停复牌日期", 1
    if re.search("补充确认.*关联方|补充披露.*关联交易|补充确认.*关联交易", t) and not re.search("日常|预计|管理制度", t):
        yield "历史关联方及交易补披露", 1
    if re.search("存单.*质押|质押.*存单", t) and not re.search("解押|解除|已归还|不存在", t):
        yield "存单质押事项待核", 1
    if re.search("(?:自查发现|存在|涉及|发现).{0,14}(?:资金占用|占用资金|违规担保)|"
                 "(?:资金占用|占用资金|违规担保).{0,15}(?:清偿|偿还|整改|解决|归还)", t) and not re.search(
            "是否|不存在|无违规|未发生|已消除|已归还|完成整改|尚未发现|制度|情况表|汇总表|专项审计|防范", t):
        yield "资金占用或违规担保待核", 2
