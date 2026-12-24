# -*- coding: utf-8 -*-
"""C 候选的收盘证据。仅供 QMT 外部工作进程调用，不写交易文件、注册表或密钥。

历史基线取信号日前已披露信息。实时核验还按入库和展示时刻检查新增公告，只能收紧。
检索覆盖至计划买入日的落款，不能把未来落款当作实际披露时刻。已核正文按公告 ID 匹配。
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import time
import unicodedata
from pathlib import Path

BJ = dt.timezone(dt.timedelta(hours=8))
HISTORY_START = "20150101"
INDEX_URL = "https://np-anotice-stock.eastmoney.com/api/security/ann"
PRO_URL = "https://api.tushare.pro"
HISTORY_TITLES = ("立案", "行政处罚", "结案", "终止调查")
YEAR_DAYS = 365
SEEN_DAYS = 10
MIN_HALT_DAYS = 5
AUDIT_COUNT = 2
AUDIT_OK = "标准无保留意见"
AUDIT_BLOCK = {"否定意见", "无法表示意见"}
FACT_TYPES = {"REPORT_MISSTATEMENT", "GOING", "OTHER_DECISION", "THIRD_PARTY", "REORG_WARNING",
              "AUDIT_REVIEWED"}


class EvidenceError(ValueError):
    """仅抛出不包含账户、原始请求和供应商响应的错误。"""


class TemporaryFetchError(EvidenceError):
    """仅标记暂时性传输中断，原调用方仍可统一捕获 EvidenceError。"""


class FetchBudgetExpired(TemporaryFetchError):
    """尚未发出请求，本轮取证时间已用尽。"""


def interrupted(exc):
    from requests import exceptions as errors
    return (isinstance(exc, (TimeoutError, ConnectionError, errors.Timeout, errors.ConnectionError))
            and not isinstance(exc, errors.SSLError))


def _need(flag, message):
    if not flag:
        raise EvidenceError(message)


def _date(s):
    _need(isinstance(s, str) and re.fullmatch(r"[0-9]{8}", s), "证据日期格式不符")
    try:
        return dt.datetime.strptime(s, "%Y%m%d").date()
    except ValueError:
        raise EvidenceError("证据日期无效") from None


def _compact(s):
    _need(isinstance(s, str) and re.match(r"^\d{4}-\d\d-\d\d(?:\s|T|$)", s),
          "公告日期格式不符")
    v = s[:10].replace("-", "")
    _date(v)
    return v


def _start(day):
    return (_date(day) - dt.timedelta(days=YEAR_DAYS)).strftime("%Y%m%d")


def _token(root):
    p = Path(root) / ".env"
    if p.is_file():
        for row in p.read_text(encoding="utf-8-sig").splitlines():
            k, sep, v = row.strip().partition("=")
            if sep and k.strip() == "TUSHARE_TOKEN" and v.strip():
                return v.strip().strip('"').strip("'")
    return os.environ.get("TUSHARE_TOKEN", "").strip()


class Source:
    """单候选共享短连接，不在报价/下单线程内使用。"""

    def __init__(self, session, token):
        self.session = session
        self.token = token
        self.until = time.monotonic() + 75.0
        self.last = 0.0

    def fetch(self, url, label, **kwargs):
        transport_only = True
        for attempt in range(2):
            delay = self.last + 0.60 - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            budget = self.until - time.monotonic()
            if budget <= 1.0:
                # 如果前次返回了损坏的内容，不能用随后的超时掩盖它。
                reason = FetchBudgetExpired if transport_only else EvidenceError
                raise reason("采集超时，需重试")
            self.last = time.monotonic()
            try:
                method = "POST" if url == PRO_URL else "GET"
                with self.session.request(method, url, allow_redirects=False,
                                          timeout=(min(5, budget / 2), min(10, budget / 2)), **kwargs) as response:
                    _need(response.status_code not in (401, 403, 429), label + "访问受限")
                    if transport_only and response.status_code in (408, 500, 502, 503, 504):
                        raise TemporaryFetchError(label + "未返回有效响应")
                    _need(response.status_code == 200, label + "未返回有效响应")
                    obj = response.json()
                    _need(isinstance(obj, dict) and isinstance(obj.get("data"), dict),
                          label + "响应不完整")
                    return obj
            except EvidenceError:
                raise
            except (OSError, ValueError) as exc:
                transport_only = transport_only and interrupted(exc)
                if attempt:
                    kind = TemporaryFetchError if transport_only else EvidenceError
                    raise kind(label + "连接或解析失败") from None
                time.sleep(1)

    def tushare(self, name, columns, **params):
        body = dict(api_name=name, token=self.token, params=params, fields=",".join(columns))
        obj = self.fetch(PRO_URL, name, json=body)
        _need(obj.get("code") == 0, name + "请求失败")
        data = obj["data"]
        fields, rows = data.get("fields"), data.get("items")
        _need(isinstance(fields, list) and len(set(fields)) == len(fields) and set(columns) <= set(fields)
              and isinstance(rows, list) and len(rows) < 5000, name + "字段缺失或疑似截断")
        result = []
        for values in rows:
            _need(isinstance(values, list) and len(values) == len(fields), name + "列数不符")
            row = dict(zip(fields, values))
            if "ts_code" in params:
                _need(row.get("ts_code") == params["ts_code"], name + "证券不匹配")
            result.append(row)
        return result

    def notices(self, code, first, last, keyword=""):
        args = dict(sr=-1, ann_type="A", stock_list=code[:6], page_size=100, client_source="web",
                    begin_time=_date(first).isoformat(), end_time=_date(last).isoformat())
        if keyword:
            args["title"] = keyword
        total = None
        rows = {}
        for page in range(1, 51):
            args["page_index"] = page
            data = self.fetch(INDEX_URL, "公告索引", params=args)["data"]
            hits = data.get("total_hits")
            _need(type(hits) is int and 0 <= hits <= 5000 and data.get("page_index") == page
                  and data.get("page_size") == 100 and isinstance(data.get("list"), list),
                  "公告分页异常")
            if total is None:
                total = hits
            _need(hits == total and len(data["list"]) == min(100, total - len(rows)),
                  "公告缺页或分页期间已更新")
            for item in data["list"]:
                rec = _notice(item, code)
                art = rec["art"]
                _need(first <= rec["date"] <= last and art not in rows,
                      "公告越界、重复或检索条件错误")
                rows[art] = rec
            if len(rows) == total:
                # 东方财富会对“终止调查”等分词，分页核对后再精确筛选。
                return {k: v for k, v in rows.items() if keyword in v["title"]}
        raise EvidenceError("公告索引过长")

    def announcement_file(self, code, day, through=None):
        first = _start(day)
        last = through or day
        records = self.notices(code, first, last)
        _need(any(x["visible"] < day for x in records.values()), "近一年公告为空")
        for title in HISTORY_TITLES:
            extra = self.notices(code, HISTORY_START, last, title)
            # 同一披露在关键词库可能同时有原公告和转载编号。仅三项全同才视为同一条。
            def identities(rows):
                return {(r["date"], r["visible"], r["title"]) for r in rows.values()
                        if title in r["title"] and r["date"] >= first}
            _need(identities(records) == identities(extra),
                  "近期与跨年公告索引不一致")
            for art, rec in extra.items():
                _need(art not in records or records[art] == rec, "重复公告信息冲突")
                records[art] = rec
        return sorted(records.values(), key=lambda v: (v["visible"], v["art"]))

    def fundamentals(self, code, day, audit_through=None):
        first = _start(day)
        last = (_date(day) - dt.timedelta(days=1)).strftime("%Y%m%d")
        # fina_audit 请求里的 end_date 是“公告结束日期”，返回行里的 end_date 才是报告期。
        # 实时取至采集当天。原历史年审、停复牌和日历的计算截止日仍由信号日决定。
        if audit_through is not None:
            _need(_date(audit_through) >= _date(day), "年审查询时点无效")
        names = self.tushare("namechange", ("ts_code", "ann_date", "start_date", "name", "change_reason"),
                             ts_code=code)
        audits = self.tushare("fina_audit", ("ts_code", "ann_date", "end_date", "audit_result"),
                              ts_code=code, start_date=HISTORY_START, end_date=audit_through or last)
        halts = self.tushare("suspend_d", ("ts_code", "trade_date", "suspend_timing", "suspend_type"),
                             ts_code=code, start_date=first, end_date=last)
        calendar = self.tushare("trade_cal", ("exchange", "cal_date", "is_open"),
                                exchange="SSE", start_date=first, end_date=day)
        return names, audits, halts, calendar


def _notice(item, code):
    _need(isinstance(item, dict) and isinstance(item.get("codes"), list)
          and any(c.get("stock_code") == code[:6] for c in item["codes"]), "公告主体代码不匹配")
    art = item.get("art_code")
    _need(isinstance(art, str) and re.fullmatch("AN[0-9]{8,32}", art), "公告编号异常")
    title = item.get("title")
    _need(isinstance(title, str) and title.strip(), "公告无标题")
    title = re.sub(r"<[^>]*>|\s", "", title).replace("：", ":")
    date = _compact(item.get("notice_date"))
    visible = max([date] + [_compact(item[key]) for key in ("eiTime", "display_time") if item.get(key)])
    return dict(art=art, date=date, visible=visible, title=title,
                indexed=item.get("eiTime"), displayed=item.get("display_time"))


def _name_status(rows, day):
    history = {}
    pending = []
    for row in rows:
        start, ann = row["start_date"], row["ann_date"]
        _date(ann)
        if ann >= day:
            continue
        _date(start)
        name = row["name"]
        _need(isinstance(name, str) and name.strip(), "证券名称缺失")
        risk = bool(re.search(r"ST|退市|退$|^PT", name.upper())) or row.get("change_reason") in ("退市整理期", "高风险警示")
        if start > day:
            if risk:
                pending.append(start)
            continue
        _need(start not in history, "同一日有多条简称记录")
        history[start] = risk
    _need(history, "缺少当时的证券简称记录")
    seq = sorted(history)
    removed = [d for prev, d in zip(seq, seq[1:]) if history[prev] and not history[d] and d >= _start(day)]
    return history[seq[-1]], min(pending, default=""), max(removed, default="")


def _audit_history(rows, day):
    history = {}
    for row in rows:
        ann, end = row["ann_date"], row["end_date"]
        _date(ann)
        if ann >= day:
            continue
        _date(end)
        if not end.endswith("1231"):
            continue
        result = row["audit_result"]
        _need(ann > end and isinstance(result, str) and result.strip(), "年审记录缺失或时间异常")
        previous = history.get(end)
        if previous is None or ann > previous[0]:
            history[end] = ann, result.strip()
        elif ann == previous[0]:
            _need(result.strip() == previous[1], "同日年审记录冲突")
    _need(history, "缺少可用年审记录")
    expected_year = int(day[:4]) - (1 if day[4:] >= "0502" else 2)
    _need(int(max(history)[:4]) >= expected_year, "最新年审记录尚未齐备")
    return history


def _halt_streak(rows, calendar, day):
    first = _start(day)
    sessions = {}
    for row in calendar:
        d = row["cal_date"]
        _date(d)
        _need(row["exchange"] == "SSE" and str(row["is_open"]) in ("1", "0")
              and first <= d <= day and d not in sessions, "交易日历不完整")
        sessions[d] = str(row["is_open"]) == "1"
    _need(len(sessions) == YEAR_DAYS + 1 and sessions.get(day), "日历缺日或信号日未开市")
    closed = set()
    for row in rows:
        d = row["trade_date"]
        _date(d)
        _need(first <= d < day and sessions.get(d) and row["suspend_type"] in ("S", "R"),
              "停复牌数据日期或类型异常")
        if row["suspend_type"] == "S" and not row["suspend_timing"]:
            closed.add(d)
    count = best = 0
    for d in sorted(k for k, op in sessions.items() if op and k < day):
        count = count + 1 if d in closed else 0
        best = max(best, count)
    return best


def _registry():
    table = json.loads(Path(__file__).with_name("c_risk_verified_events.json").read_text("utf-8"))
    _need(isinstance(table, dict) and table, "公告正文核对记录缺失")
    for art, row in table.items():
        _date(row["published"])
        _need(re.fullmatch("AN[0-9]{8,32}", art) and row["title"] and row["note"]
              and row["fact"] in FACT_TYPES
              and re.fullmatch(r"[0-9]{6}\.(?:SH|SZ|BJ)", row["code"])
              and row["published"] >= art[2:10] and row["source"].startswith("https://"), "公告正文核对记录字段异常")
    return table


def _classify(title):
    """仅根据可见标题识别明确事项。处罚事由和处罚主体不明时必须核正文。"""
    t = title.split(":", 1)[-1]
    third = (re.search(r"股东|高级管理|子公司|参股|关联方|分公司|下属医院|高管|监事|董事|副总|实控人|实际控制人|自然人", t)
             and not re.search(r"公司[及和、]|本公司.*[、和及]|公司被债权人", t))
    if re.search("立案调查|立案通知|立案告知|立案稽查|行政处罚|结案通知|终止调查|撤销案件|不予处罚", t):
        if re.search("法院|公安|仲裁|专利|无效宣告|海关|税务|行政处罚.*整改|追溯调整|安全生产|生态环境|国家发展和改革委员会|环保部门|财政部|工业和信息化部|是否存在|是否.*立案", t):
            return ""
        if third:
            return "THIRD_PARTY"
        if re.search("不予处罚|免于处罚|撤销案件|终止调查|结案通知", t):
            return "CLOSED"
        if re.search("行政处罚.*事先|事先.*行政处罚|立案调查|立案告知|立案通知|立案稽查", t):
            return "PENDING"
        return "CHECK_PENALTY"
    if re.search("非标.*消除|持续经营.*消除", t):
        return "RESOLVED"
    if re.search("持续经营.*不确定", t):
        return "GOING"
    if not third and re.search("财务造假|财报虚假记载|定期报告虚假记载", t):
        return "CHECK_PENALTY"
    if not third and re.search("破产|重整", t):
        if re.search("执行完毕|终结|完成重整|撤回.*申请|不予受理", t):
            return "REORG_CLOSED"
        if re.search("公司被.*申请.*重整|法院.*受理.*重整|公司.*申请.*破产|法院.*宣告.*破产|申请公司重整", t):
            return "REORG"
    if re.search("风险警示|退市|终止上市", t) and not re.search("转债|债券|公司债", t):
        if re.search("撤销|撤消|取消", t) and not re.search("申请|继续实施|叠加|未获|不予", t):
            return "REMOVED"
        return "WARNING"
    if (re.search("停牌|复牌", t) and ("股票" in t or not re.search("公司债|转债|转股|债券", t))
            and not re.search("购回|停牌前|盘中临时停牌|不存在|不涉及|不停牌|不需停牌|不申请|不予", t)):
        return "RESUME" if "复牌" in t else "SUSPEND"
    return ""


def _event_history(records, code, day, registry):
    before, same = [], []
    seen = set()
    for rec in records:
        art, title, disclosed = rec["art"], rec["title"], rec["visible"]
        _date(disclosed)
        _need(art not in seen, "公告重复")
        seen.add(art)
        if disclosed > day:
            continue
        kind = _classify(title)
        reviewed = registry.get(art)
        if reviewed and reviewed["published"] <= day:
            _need(code == reviewed["code"] and title == reviewed["title"], "公告正文核对记录与索引不符")
        def add_event(visible, what, source):
            if what:
                target = same if visible == day else before
                target.append(dict(art=art, visible=visible, title=title, fact=what, source=source))
        if not reviewed or reviewed["published"] > disclosed or reviewed["fact"] == "AUDIT_REVIEWED":
            add_event(disclosed, kind, "https://pdf.dfcfw.com/pdf/H2_" + art + "_1.pdf")
        if reviewed and reviewed["published"] <= day:
            for fact in (("REORG", "WARNING") if reviewed["fact"] == "REORG_WARNING" else (reviewed["fact"],)):
                add_event(max(disclosed, reviewed["published"]), fact, reviewed["source"])
    _need(any(r["visible"] < day and r["visible"] >= _start(day) for r in records), "未取得近一年公告")
    for art, row in registry.items():
        if row["code"] == code and row["published"] < day and (row["published"] >= _start(day)
                or any(w in row["title"] for w in HISTORY_TITLES)):
            _need(art in seen, "公告索引缺少已核实的公开记录")
    return sorted(before, key=lambda e: (e["visible"], e["art"])), same


def _index_time(raw):
    """索引使用北京时间，毫秒有 :000 和 .0 两种形式。日期本身不证明已发布。"""
    _need(isinstance(raw, str) and re.fullmatch(
        r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:[:.]\d{1,6})?(?:Z|[+-]\d\d:\d\d)?", raw),
        "新增风险公告缺少有效发布时间")
    try:
        value = dt.datetime.fromisoformat(re.sub(r"^(.{19}):", r"\1.", raw).replace("Z", "+00:00"))
    except ValueError:
        raise EvidenceError("新增风险公告发布时间无效") from None
    return value.astimezone(BJ) if value.tzinfo else value.replace(tzinfo=BJ)


def title_key(title):
    """去掉代码和简称前缀、日期后缀、标点、全半角差别的标题，供两个网站的公告目录互相比对。"""
    t = unicodedata.normalize("NFKC", re.sub(r"<[^>]*>|\s", "", title))
    for _ in range(2):  # 有的写成“代码:简称:标题”。
        if ":" in t[:12]:
            t = t.split(":", 1)[1]
    t = re.sub(r"\(\d{4}/\d\d?/\d\d?\)$", "", t)  # 有的在末尾带公告日期，日期另外比对。
    return re.sub(r"[^0-9A-Za-z*\u4e00-\u9fff]", "", t)


def seen_titles(rows, signal, observed):
    """本轮已经公开、已经核过的近期公告，按“日期 标题”记录。备用来源据此判断之后有没有新公告。"""
    first, titles = (_date(signal) - dt.timedelta(days=SEEN_DAYS)).strftime("%Y%m%d"), set()
    for row in rows:
        if row["date"] < first:
            continue
        try:
            times = [_index_time(row[key]) for key in ("indexed", "displayed") if row.get(key)]
        except EvidenceError:
            continue  # 时刻不可靠的不算核过，备用来源会把它当成新公告。
        if max(times) <= observed if times else row["date"] < observed.astimezone(BJ).strftime("%Y%m%d"):
            titles.add(row["date"] + " " + title_key(row["title"]))
    return sorted(titles)


def _fresh_kind(title):
    """沿用既有主体判断，补充只在候选复查时使用的风险标题。"""
    kind = _classify(title)
    t = title.split(":", 1)[-1]
    if kind == "THIRD_PARTY":
        # 只有股东被查不影响公司。标题同时明确涉及上市公司时不能漏过。
        if not re.search("上市公司|本公司|(?<!子)公司被.*立案|(?<!子)公司收到.*立案", t):
            return kind
        return "CHECK_PENALTY"
    if kind in ("PENDING", "WARNING", "SUSPEND", "REORG", "GOING", "CHECK_PENALTY"):
        return kind
    if re.search("股票.*停复牌|停复牌.*股票|股票.*停牌.*复牌", t) and "不停牌" not in t:
        return "CHECK_HALT"
    if (re.search("非标.*审计|审计.*非标|无法表示意见|否定意见|(?<!无)保留意见", t)
            and not re.search("影响.*消除|内部?控制|子公司|参股", t)):
        return "CHECK_AUDIT"
    if re.search("子公司|股东|实际控制人|董事|监事|高管|参股", t):
        return kind
    if re.search("证监.*立案|被立案|立案进展", t) and not re.search("未被|不存在|未收到|不予|终止|结案|撤销|法院|公安|是否", t):
        return "PENDING"
    if not kind and re.search("被.*申请.*重整|重整.*进展|受理.*破产|进入破产", t):
        return "CHECK_REORG"
    if re.search("可能.*实施[*]?ST|变更为[*]?ST", t, re.I):
        return "WARNING"
    return kind


def _fresh_event(rec, registry, code, day, through, observed):
    """只读已取得且当时已可见的告警。缺少可靠时刻时不得把风险记录当作无事发生。"""
    today = observed.strftime("%Y%m%d")
    art = rec["art"]
    reviewed = registry.get(art)
    published = reviewed["published"] if reviewed else ""
    if rec["visible"] < day and published < day:
        return None
    kind = _fresh_kind(rec["title"])
    # 核对表只有发布日期，没有发布时刻。当日不能据它推翻索引里的风险。
    if reviewed and published < today:
        _need(reviewed["code"] == code and reviewed["title"] == rec["title"],
              "新增公告正文核对记录与索引不符")
        if reviewed["fact"] != "AUDIT_REVIEWED":
            kind = reviewed["fact"]
    if not kind or kind in ("THIRD_PARTY", "OTHER_DECISION", "CLOSED", "REORG_CLOSED",
                            "REMOVED", "RESUME", "RESOLVED", "AUDIT_REVIEWED"):
        return None
    times = [_index_time(rec[key]) for key in ("indexed", "displayed") if rec.get(key)]
    _need(times and max(times) <= observed and rec["date"] <= through,
          "新增风险公告的可见时刻尚未核实，需重查")
    return dict(art=art, title=rec["title"], fact=kind, notice_date=rec["date"],
                available_at=max(times).isoformat(), source="https://pdf.dfcfw.com/pdf/H2_" + art + "_1.pdf")


def _tighten(result, records, registry, names, audits, observed, through):
    """在历史分级上叠加已披露的新风险。撤销、复牌等均不解锁本次候选。"""
    day = result["signal_date"]
    today = observed.strftime("%Y%m%d")
    facts = result["facts"]
    flags = facts["flags"]
    additions = []
    facts.update(observed_at=observed.isoformat(), notice_through=through, fresh_events=additions)
    result["same_day_alerts"] = additions
    blocks, pending = [], []
    for rec in records:
        try:
            event = _fresh_event(rec, registry, result["code"], day, through, observed)
        except EvidenceError as exc:
            pending.append(str(exc))
            continue
        if not event:
            continue
        additions.append(event)
        kind = event["fact"]
        if kind == "REPORT_MISSTATEMENT":
            flags.update(financial=1, clean_years=0)
            facts["standard_after_penalty"] = 0
        elif kind in ("PENDING", "WARNING", "SUSPEND", "REORG", "REORG_WARNING", "GOING"):
            key = {"PENDING": "unresolved", "WARNING": "warning", "SUSPEND": "announced_halt"}.get(
                kind, "reorganization")
            flags[key] = 1
            if kind == "REORG_WARNING":
                flags["warning"] = 1
        else:
            pending.append("新增公告需核正文 " + event["title"][:65])
            continue
        blocks.append("新增公告 " + event["title"][:65])
    # 更名、年审表只有公告日，尚未过完披露日的风险先待核，不能作恢复依据。
    for rows, key in ((names, "warning"), (audits, "adverse")):
        for row in rows:
            ann = row["ann_date"]
            if not day <= ann <= today:
                continue
            if key == "warning":
                risk = (re.search(r"ST|退市|退$|^PT", row["name"].upper())
                        or row.get("change_reason") in ("退市整理期", "高风险警示"))
                msg = "新增风险警示或退市更名"
            else:
                _need(_date(row["end_date"]) < _date(ann) and isinstance(row["audit_result"], str)
                      and row["audit_result"].strip(), "新增年审记录缺失或时间异常")
                if not row["end_date"].endswith("1231") or row["audit_result"].strip() == AUDIT_OK:
                    continue
                risk = row["audit_result"].strip() in AUDIT_BLOCK
                msg = "新增非标准年审"
                if not risk:
                    pending.append(msg + "需核正文")
                    continue
            if risk:
                if ann == today:
                    pending.append(msg + "披露时刻待核")
                else:
                    flags[key] = 1
                    blocks.append(msg)
    if pending:
        flags["unknown"] = 1
    if blocks:
        result.update(decision="BLOCK", reason="、".join(dict.fromkeys(blocks)))
    elif pending and result["decision"] != "BLOCK":
        result.update(decision="UNKNOWN", reason="、".join(dict.fromkeys(pending)))
    return result


def _judge(code, day, fundamentals, records, registry, observed_at=None, notice_through=None):
    names, audits, halts, calendar = fundamentals
    active, pending, removal = _name_status(names, day)
    history = _audit_history(audits, day)
    streak = _halt_streak(halts, calendar, day)
    events, same = _event_history(records, code, day, registry)
    last = {e["fact"]: e for e in events}

    def date(kind):
        return last.get(kind, {}).get("visible", "")

    def open_event(kind, *ends):
        return bool(date(kind)) and date(kind) >= max(date(x) for x in ends)

    report = date("REPORT_MISSTATEMENT")
    standard = 0
    if report:
        previous = None
        for end in sorted(history, reverse=True):
            if end <= report or history[end][1] != AUDIT_OK:
                break
            if previous is not None and previous - int(end[:4]) != 1:
                break
            standard += 1
            previous = int(end[:4])
    facts = dict(active_st=active, pending_st=pending, st_removed=removal, longest_halt=streak,
                 annual_audits={k: list(history[k]) for k in sorted(history)[-3:]},
                 standard_after_penalty=standard, announcement_count=sum(r["visible"] < day for r in records),
                 verified_date_limit=day, events=list(last.values()))
    blocks, unknowns, limits = [], [], []
    warning = bool(active or pending or open_event("WARNING", "REMOVED"))
    if warning:
        blocks.append("已披露风险警示或退市风险")
    # 候选来自已成交的信号日行情。此前停牌已实际发生的，按历史长停统计，
    # 不以当日或日后的复牌公告回填；另有尚未生效的停牌预告才拦截。
    prior_stop = max((h["trade_date"] for h in halts if h["suspend_type"] == "S"
                      and not h["suspend_timing"]), default="")
    announced_halt = open_event("SUSPEND", "RESUME") and date("SUSPEND") > prior_stop
    if announced_halt:
        blocks.append("已披露停牌，未见复牌公告")
    unresolved = open_event("PENDING", "CLOSED", "OTHER_DECISION", "REPORT_MISSTATEMENT")
    if unresolved:
        blocks.append("公司立案或处罚预告未见终结")
    reorganization = open_event("REORG", "REORG_CLOSED") or open_event("GOING", "RESOLVED")
    if reorganization:
        blocks.append("持续经营重大不确定性或破产重整")
    adverse = history[max(history)][1] in AUDIT_BLOCK
    if adverse:
        blocks.append("最新年审" + history[max(history)][1])
    elif history[max(history)][1] != AUDIT_OK and not blocks:
        # 带强调事项或保留意见本身并不等于持续经营风险。若未核实涉及事项，
        # 不能仅凭审计结果字符串排除“持续经营重大不确定性”段落。
        if date("AUDIT_REVIEWED") < history[max(history)][0]:
            unknowns.append("最新非标准年审涉及事项需核正文")
    if report:
        if standard < AUDIT_COUNT:
            blocks.append("财报失实后连续标准年审不足两次")
        else:
            limits.append("财报失实后已连续至少两次标准年审")
    if "CHECK_PENALTY" in last:
        unknowns.append("处罚主体或事由待核正文 " + last["CHECK_PENALTY"]["art"])
    if removal:
        limits.append("近一年摘帽")
    if streak >= MIN_HALT_DAYS:
        limits.append("近一年连续全天停牌%d个交易日" % streak)
    facts["flags"] = {
        "unresolved": int(unresolved), "warning": int(warning),
        "reorganization": int(reorganization), "adverse": int(adverse),
        "financial": int(bool(report)), "clean_years": standard, "former_st": int(bool(removal)),
        "long_halt": int(streak >= MIN_HALT_DAYS), "unknown": int(bool(unknowns)),
        "announced_halt": int(announced_halt),
    }
    decision = "BLOCK" if blocks else "UNKNOWN" if unknowns else "LIMIT" if limits else "NORMAL"
    reason = "、".join(blocks or unknowns or limits) or "已核信息未触发分级条件"
    if observed_at is not None:
        return _tighten(dict(code=code, signal_date=day, decision=decision, reason=reason, facts=facts),
                        records, registry, names, audits, observed_at, notice_through)
    # 保留旧研究回放。仅有日期、未保存采集时刻的档案不能回填盘后已知信息。
    if same:
        titles = list(dict.fromkeys(e["title"] for e in same))
        reason += "；信号日另有%d条相关公告，仅提示、不计入本次分级（%s）" % (len(titles), titles[0][:65])
    return dict(code=code, signal_date=day, decision=decision, reason=reason, facts=facts,
                same_day_alerts=same)


def build_evidence(code, signal_date, project_root, planned_buy_date=None):
    """只读核验，异常一律待核。不得将服务器错误正文或鉴权信息传入计划。"""
    fetched = False
    try:
        _need(isinstance(code, str) and re.fullmatch(r"[0-9]{6}\.(?:SH|SZ|BJ)", code), "证券代码无效")
        today = dt.datetime.now(BJ).date()
        _need(_date(signal_date) <= today, "信号日尚未到达")
        if planned_buy_date is not None:
            _need(_date(planned_buy_date) >= today and signal_date < planned_buy_date, "超出计划核验窗口")
        through = planned_buy_date or today.strftime("%Y%m%d")
        token = _token(project_root)
        _need(token, "未配置 Tushare 凭据")
        registry = _registry()
        import requests
        with requests.Session() as session:
            session.trust_env = False
            source = Source(session, token)
            fundamentals = source.fundamentals(code, signal_date, today.strftime("%Y%m%d"))
            observed = dt.datetime.now(BJ)
            _need(observed.date() == today and observed.strftime("%Y%m%d") <= through, "核验跨日，需重试")
            records = source.announcement_file(code, signal_date, through)
        fetched = True
        result = _judge(code, signal_date, fundamentals, records, registry, observed, through)
        result["facts"]["recent_titles"] = seen_titles(records, signal_date, observed)
        return result
    except EvidenceError as exc:
        reason = str(exc)
    except Exception as exc:
        reason = "风险证据采集或核验失败（%s）" % type(exc).__name__
    return dict(code=code, signal_date=signal_date, decision="UNKNOWN", reason=reason,
                facts={}, same_day_alerts=[], fetched=fetched)
