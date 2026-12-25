"""只把七类明确的发行人事实转成排除原因。与提醒等级、C 原有核验相互独立。"""

from __future__ import annotations

import datetime as dt
import re
import unicodedata

from qmt_native_phase0.qn_c_risk_evidence import AUDIT_BLOCK
from qmt_native_phase0.qn_disclosures import CASE_TITLE, HARM, ISSUER

CASE = "公司被证监会立案且未核到结案"
FALSE = "公司财务造假或财报重大虚假记载"
ST = "已公告风险警示或可能被实施风险警示"
EXIT = "已公告终止上市或存在终止上市风险"
HALT = "已明确股票停牌"
AUDIT = "财报审计否定或无法表示意见"
DISTRESS = "重大持续经营风险或破产重整，须复核"
EXCLUDE = (CASE, FALSE, ST, EXIT, HALT, AUDIT, DISTRESS)
AUTHORITY = re.compile("证监会|中国证券监督管理委员会|证监立案字")
DATE = re.compile(r"(20\d{2})[年./-](\d{1,2})[月./-](\d{1,2})日?")
SUBJECT = re.compile("本公司|上市公司|(?<!子)公司(?:A股)?股票|本行|本集团")
WATCH = re.compile(
    "停复牌|停牌|现金选择权|收购请求权|配股发行公告|配股提示|吸收合并|风险提示|重大事项公告|"
    "风险警示|终止上市|(?:^|年度)审计报告|非标|否定意见|无法表示意见|持续经营|"
    "重整|破产|财务造假|虚假记载|行政处罚|立案|结案|终止调查|无法按期披露|无法在法定|"
    "撤回(?:前述|原|上述)?(?:会计差错)?更正|继续调查|另行调查"
)
# 审计报告原文动辄上百页，结论已由结构化年审给出，不再读原件（2026-12-24 用户要求）。对它的说明、更正公告照读。
AUDIT_REPORT = re.compile("审计报告(?!.*(?:说明|公告|意见|事项|情况))")
NON_ISSUER = re.compile(
    "控股股东|实际控制人|实控人|股东个人|子公司|参股公司|关联方|标的公司|交易对方|"
    "董事长|高级管理人员|独立董事|原董事|会计师事务所被"
)
DENIED = re.compile(
    "不存在|未发生|未涉及|未发现|未触及|未达到|未构成|未被|不涉及|不会|不适用|"
    "不构成|无需|不需要|不触及|并无|不属于|不予|是否|没有|澄清|传闻|假设|不导致"
)

# 立案处罚、重整、退市警示这几类公告只看标题会漏掉红色风险，没读到原文就不能当作没有风险（2026-12-25 用户要求）。
MUST_READ = frozenset((
    "立案", "处罚预告", "处罚决定待核", "处罚事项待核", "财报处罚线索待核", "立案性质待核", "主体或事由待核",
    "立案与结案并列待核", "结案进展待核", "财务或持续经营风险待核", "可能实施警示或退市", "警示进展待核",
))
# 评级机构、受托管理人和独立董事的转述，以及上市时的例行承诺，都不是公司出事的公告。
RELAYED = re.compile("评级|资信|受托管理|独立董事|回购承诺")


def clean(value):
    return re.sub(r"\s+|<[^>]{0,160}>", "", unicodedata.normalize("NFKC", value))


def halt_date(body, buy):
    """日期与股票停牌须在同一局部语句。历史、条件、复牌日和仅停转股均不作当前结论。"""
    text = clean(body)
    for sentence in re.split(r"[。;；!?]", text):
        for m in DATE.finditer(sentence):
            try:
                day = dt.date(*map(int, m.groups())).strftime("%Y%m%d")
            except ValueError:
                continue
            if day < buy:
                continue
            before = sentence[max(0, m.start() - 110) : m.start()]
            after = sentence[m.end() : m.end() + 105]
            # 配股日程表必须同时出现缴款起止、起始日、区间和全天停牌。不能取登记日或缴款截止日。
            if (
                re.search(r"[RT]\+1日?至[RT]\+5日?$", before, re.I)
                and re.match(r"[-至~]20\d{2}年\d{1,2}月\d{1,2}日.{0,16}缴款.{0,55}全天停牌", after)
                and "配股" in text
                and not re.search("已取消配股|已终止本次配股", text)
            ):
                return day
            if "配股" in before and re.match(
                r"\([RT]\+1日\)至20\d{2}年\d{1,2}月\d{1,2}日" r"\([RT]\+6日\),公司股票停牌", after, re.I
            ):
                return day
            if "停牌" not in after:
                continue
            head = after.split("停牌", 1)[0]
            if DATE.search(head) or len(head) > 52:
                continue
            prev = re.sub(r"\([^()]{0,45}\)", "", before)
            # PDF 表头经常直接连到下一项正文。只截断已结束的表格，不裁掉同句的假设条件。
            clause = re.split(r"复牌日.{0,50}股停牌20\d{2}[./年]\d{1,2}[./月]\d{1,2}日?\d{1,2}、", prev)[-1]
            # 《停复牌》是规则名称，并非公司在公告复牌。保留规则名称外的条件和否定词。
            clause = re.sub(r"《[^《》]{0,70}停复牌》", "", clause)
            context = clause[-65:] + head
            if re.search(
                "若|倘|如果|可能|预计|拟于|假如|视情况|申请中|尚需|复牌|转股|"
                "停牌前|停牌期间|临时|不确定|无需|不停牌|不会|终止停牌|不超过|未获批准",
                context,
            ) or NON_ISSUER.search(context):
                continue
            if re.search("可转债|债券", context) and not re.search(
                "股票.{0,16}(?:及|与|和).{0,12}债", context
            ):
                continue
            if re.search(r"(?:股票|本公司A股|公司A股|本公司股份|本行A股)[^,;。]{0,34}$", prev) or re.search(
                r"(?:股票|公司A股|本公司股份|本行A股)", head
            ):
                return day
    return ""


def need_text(title, kind):
    t = AUDIT_REPORT.sub("", title.split(":", 1)[-1])
    if kind == "警示或退市公告" and not re.search("撤销|停牌|重整|吸收合并|主动终止上市", t):
        return False
    if re.search("审计委员会|聘任|制度|议事规则|募集资金|培训|年度报告摘要|法律意见书|独立董事意见", t):
        return False
    return bool(WATCH.search(t) or CASE_TITLE.search(t))


def _direct(line, title=False):
    """只用发行人肯定披露；ST、终止上市两项包括发行人明确披露的可能性。"""
    found = set()
    if NON_ISSUER.search(line) or DENIED.search(line) or re.search("问询函|立案标准|实施办法|管理办法", line):
        return found
    if re.search("公司债|转债|债券|优先股|存托凭证|基金", line) and "公司股票" not in line:
        return found
    if not title and not SUBJECT.search(line):
        return found
    if re.search("申请撤销|拟撤销|已撤销|取消|撤消|撤销.*警示|消除|解除", line) and not re.search(
        "继续实施|叠加|同时实施|仍实施|新增|暨实施|变更为|未能撤销", line
    ):
        return found
    if not title and re.search("如果|若|如公司|假如|倘|法律法规规定|根据.*第.{1,10}条规定.*一旦", line):
        return found
    warning = re.sub(r"(?<!未)(?<!不)(?<!无法)避免了[^,，。;；]{0,24}风险警示(?:处理)?", "", line)
    if re.search(
        r"(?:被|将|可能|或将|继续|叠加|实行|实施|触及|存在).{0,16}(?:风险警示|[*]?ST(?:处理|风险|的|$))"
        r"|风险警示(?:的)?风险提示|(?:实施|实行)(?:其他|退市)?风险警示",
        warning,
        re.I,
    ):
        found.add(ST)
    if re.search("终止上市|强制退市|退市整理期", line) and re.search(
        "可能|将|强制|终止上市决定|终止上市风险|存在|进入退市整理期|终止上市的公告|终止上市公告|触及", line
    ):
        found.add(EXIT)
    if re.search("若|一旦|假如|可能|涉嫌|拟申请|风险提示|事先告知|或将|申请受理|尚未受理", line):
        return found
    if (
        HARM.search(line)
        and re.search("经查|查明|认定|处罚决定|确认存在|存在财务造假|存在重大虚假记载", line)
        and not re.search("保证|承诺|责任声明|未有|无虚假|无重大虚假", line)
    ):
        found.add(FALSE)
    if (
        re.search("无法表示意见|否定意见", line)
        and re.search("财务报表|财务报告|年度报告|年度审计|审计报告|年报", line)
        and not re.search("内控|内部控制|上期|以前年度|上一年度|影响消除|模拟|备考|专项鉴证", line)
    ):
        found.add(AUDIT)
    if re.search(
        "持续经营.{0,12}(存在重大不确定|存在重大风险|存在严重|重大疑虑|能力丧失)|"
        "重大持续经营风险|进入(?:破产)?重整程序|受理.{0,22}(?:破产|重整)|裁定.{0,20}(?:破产|重整)|"
        "宣告.{0,12}破产|破产重整进展",
        line,
    ) and not re.search("预重整|未获|未被|终结|执行完毕|撤回|驳回", line):
        found.add(DISTRESS)
    return found


def _direct_investigation(row, title, body):
    """收件人全称和简称说明可能隔开“公司”和“收到”。只接受发行人的明确监管决定。"""
    if ("立案告知书" not in title or NON_ISSUER.search(title)
            or re.search("处罚|结案|撤销|终止|进展|传闻|澄清|非公司|不予|未收到|未被", title)):
        return False
    head = body[:1600]
    if (not row.get("case") or not row.get("code")
            or not re.search(r"(?:证券|股票|公司)代码:?" + re.escape(row["code"][:6]) + r"(?!\d)", head[:360])
            or re.search(r"(?:子公司|股东|实控人|关联方)[^。;]{0,50}收到|未被立案|未对公司立案", head)):
        return False
    # 必须同时见到收件、案号和明确的“对公司立案”决定，疑问或条件句不作事实。
    if not re.search(r"收到中国证券监督管理委员会[^。;]{0,45}立案告知书[^。;]{0,22}证监立案字", head):
        return False
    for sentence in re.split(r"[。;！？]", head):
        if (re.search(r"(?:中国证券监督管理委员会|(?:中国)?证监会)决定对(?:本公司|上市公司|公司)(?:进行)?立案(?:调查)?(?:[,。]|$)", sentence)
                and not DENIED.search(sentence)
                and not re.search(r"若|如果|一旦|假如|可能|尚未|并未|担心|能否|是否|拟对|预计", sentence)):
            return True
    return False


def findings(row, text, buy):
    """提取逐条事实，不保存正文。结案、复牌和更新审计的处理交给时序核验。"""
    title = clean(row["title"].split(":", 1)[-1])
    kind = row["kind"]
    body = clean(text)
    result = set()
    named = ISSUER.search(title) or re.search(
        r"(?<!子)公司(?:于|近日|因|被|将|涉嫌|已|收到).{0,28}(?:立案告知书|立案调查)", title
    )
    issuer_body = re.search(
        r"(?:本公司|上市公司|(?<!子)公司)(?:于|近日|已|被|在|\d|年|月|日){0,22}"
        r"(?:收到|被|遭).{0,55}(?:立案告知书|立案调查)",
        body[:1200],
    )
    if (
        kind == "立案"
        and row["actor"] == "公司"
        and (
            row["verified"]
            or _direct_investigation(row, title, body)
            or ((named or issuer_body) and (AUTHORITY.search(title) or AUTHORITY.search(body[:1000])))
        )
    ):
        result.add(CASE)
    if row["actor"] == "公司":
        if kind == "财报失实处罚":
            result.add(FALSE)
        if kind in ("持续经营风险", "重整与风险警示"):
            result.add(DISTRESS)
    if not re.search("非本公司|子公司|股东个人|控股股东|参股公司|实际控制人", title):
        result.update(_direct(title, True))
        if body:
            for part in re.split(r"[。;！？]", body):
                if 0 < len(part) <= 240:
                    result.update(_direct(part))
            if kind == "财报处罚线索待核" and row["actor"] == "公司" and not NON_ISSUER.search(title):
                for part in re.split(r"[。;！？]", body):
                    if HARM.search(part) and not (
                        NON_ISSUER.search(part)
                        or DENIED.search(part)
                        or re.search("保证|承诺|无虚假|没有虚假|涉嫌|如有|如果|立案标准|可能", part)
                    ):
                        if re.search(r"虚增(?:营业|收入|利润)|年度报告.{0,12}存在(?:重大)?虚假记载", part):
                            result.add(FALSE)
            day = halt_date(body, buy)
            if day:
                row["halt_date"] = day
                result.add(HALT)
        if (
            re.search("无法在法定期限|无法按期披露", title)
            and not re.search("可能|预计|是否|风险提示", title)
            and re.search("年度报告|年报|定期报告", title)
            and re.search(r"公司股票.{0,18}(?:下一|次一)交易日.{0,5}停牌", body)
            and row["date"] >= buy
        ):
            result.add(HALT)
        if (
            kind == "股票停牌公告"
            and row["date"] == buy
            and "股票" in title
            and not re.search("申请|拟|可能|预计|复牌|临时|进展|期间|核查结果|前|是否|若", title)
            and not DENIED.search(title)
            and not DATE.search(body)
            and not re.search("如公司|若公司|可能停牌|无需停牌|取消停牌|预计停牌", body)
        ):
            result.add(HALT)
    return [reason for reason in EXCLUDE if reason in result]


def unread(events):
    """公司立案、处罚、重整、退市警示的公告里，网页和 PDF 都没读到原文、也没有登记核实的。返回 {编号: 标题}。"""
    return {
        e["art"]: e["title"]
        for e in events
        if e.get("active")
        and e["kind"] in MUST_READ
        and e["actor"] in ("公司", "主体待核")
        and not (e.get("body_checked") or e.get("verified") or e.get("clearance"))
        and not RELAYED.search(e["title"])
        and need_text(e["title"], e["kind"])
    }


def exclusions(info, events):
    found = set()
    if info.get("active_st") or info.get("pending_st"):
        found.add(ST)
    audit = info.get("audit") or {}
    if audit.get("opinion") in AUDIT_BLOCK:
        found.add(AUDIT)
    for row in events:
        row.pop("red", None)
        date = row["available_at"].replace("-", "")[:8]
        for reason in row.get("facts", []):
            if reason in row.get("clearance", {}):
                continue
            if reason == CASE and not row.get("active"):
                continue
            if reason in (ST, EXIT) and date < info.get("removed", ""):
                continue
            if (
                reason == AUDIT
                and date < audit.get("disclosed", "")
                and audit.get("opinion") not in AUDIT_BLOCK
            ):
                continue
            if reason in (HALT, ST, EXIT, DISTRESS) and any(
                later["available_at"].replace("-", "")[:8] > date
                and later["code"] == row["code"]
                and not NON_ISSUER.search(later["title"])
                and (
                    (reason == HALT and later["kind"] == "复牌公告" and not row.get("halt_date"))
                    or (reason == ST and later["kind"] == "解除警示")
                    or (reason == EXIT and "终止上市风险已消除" in later["title"])
                    or (
                        reason == DISTRESS
                        and later["kind"] == "整改或重整进展"
                        and re.search("执行完毕|终结重整|重整程序终结", later["title"])
                    )
                )
                for later in events
            ):
                continue
            row.setdefault("red", []).append(reason)
            found.add(reason)
    return [reason for reason in EXCLUDE if reason in found]
