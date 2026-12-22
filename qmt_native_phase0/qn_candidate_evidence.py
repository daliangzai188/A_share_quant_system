"""外部候选证据与七类风险事实。保留提醒等级，不改写独立的 C 凭据。"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
import time
import unicodedata

from qmt_native_phase0.qn_c_risk_evidence import (
    AUDIT_BLOCK, AUDIT_OK, BJ, HISTORY_START, HISTORY_TITLES, MIN_HALT_DAYS, EvidenceError, Source, TemporaryFetchError, interrupted,
    _audit_history, _date, _halt_streak, _index_time, _name_status, _need, _registry, _start,
)
from qmt_native_phase0.qn_disclosures import (
    CASE_TITLE, LEVELS, VERIFIED, annual_update, available, classify, event, observations, resolve,
)

from qmt_native_phase0 import qn_candidate_clearance as clearance
from qmt_native_phase0.qn_candidate_documents import issuer
from qmt_native_phase0.qn_candidate_pdf import AuditExcerpt, documents, read_pdf
from qmt_native_phase0.qn_candidate_rules import exclusions, findings, need_text, halt_date

from qmt_native_phase0.qn_candidate_finance import (
    MOVE_DATES, MOVE_SESSIONS, RECENT_DAYS, review_financials,
)

CONTENT = "https://np-cnotice-stock.eastmoney.com/api/content/ann"


def _audit_match(row, web, excerpt, audit, aliases):
    """只比对应的年审意见段。哪怕三处相符也不认定全文完整，不给交易侧生成解除凭据。"""
    name, year = row["title"].split(":", 1)[0], audit["period"][:4]
    pages = excerpt.excerpt["prefix"]
    note = dict(pdf_pages=excerpt.excerpt["pages"], read_pages=len(pages), web_pages=web["count"],
                pdf_sha256=excerpt.sha256, period=audit["period"], complete=False,
                opinion_matched=False, detail="审计意见、主体或签字信息待复核")
    if not pages or issuer("".join(pages), aliases) is False:
        return note

    def compact(text):
        return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))

    pdf, body = compact("".join(pages)), compact(web["text"])
    # 不以证券简称或单个关键词认定同一份年审。必须有同文号、股东抬头、期间和完整意见段。
    pattern = (r"审计报告([\u4e00-\u9fffA-Za-z0-9()〔〕\[\]]{1,30}审字第?\d{5,24}号)"
               r"([\u4e00-\u9fffA-Za-z0-9()]{2,64}股份有限公司)全体股东:")
    sections = []
    for text in (body, pdf):
        headers = re.findall(pattern, text)
        opinions = re.findall(r"一、审计意见(.{40,2400}?)二、形成审计意见的基础", text)
        if len(headers) != 1 or len(opinions) != 1 or compact(name) not in headers[0][1]:
            return note
        sections.append((headers[0], opinions[0]))
    if sections[0] != sections[1]:
        return note
    number = re.search(r"审字第?(\d{5,24})号", pdf)
    if not number or set(re.findall(r"审字第?(\d{5,24})号", body + pdf)) != {number[1]}:
        return note
    opinion = sections[0][1]
    if (year + "年12月31日" not in opinion or year + "年度" not in opinion
            or sections[0][0][1] not in opinion
            or not all(s in opinion for s in ("我们认为", "所有重大方面", "公允反映"))
            or re.search(r"否定意见|无法表示意见|保留意见|不能|未能|无法|不公允|未公允|不符合|除.{0,200}外", opinion)
            or re.search(r"与持续经营相关的重大不确定性|强调事项|形成(?:保留|否定|无法表示)意见", pdf + body)):
        return note
    note.update(opinion_matched=True, detail="意见段与结构化年审相符，长附件未全核")
    years = re.findall(r"([〇零○一二三四五六七八九0-9]{4})年(?=[一二三四五六七八九十0-9]{1,2}月)",
                       pdf.rsplit("中国注册会计师", 1)[-1]) if "中国注册会计师" in pdf else []
    if not years:
        note["detail"] = "意见段相符，签署年份待核"
    else:
        signed = years[-1].translate(str.maketrans("〇零○一二三四五六七八九", "000123456789"))
        note["signature_year"] = signed
        if signed <= year or signed > audit["disclosed"][:4]:
            note["detail"] = "意见段相符，签署年份与报告期或披露时间不符"
    return note


class ReviewSource(Source):
    """只复用既有只读接口。正文不可得或不能核对时，保留标题和待核原因。"""

    batch = None
    calendars = None
    signal_day = None
    _audit_info = None
    _pdf_context = None
    _audit_url = None

    def bind(self, batch, signal, buy):
        self.signal_day = signal
        self.batch = batch if batch is not None and batch.period == (signal, buy) else None
        self.reused = {}
        self._audit_info = None
        self.audit_sections = {}

    def tushare(self, name, columns, **params):
        _need(bool(self.token), "缺少数据凭据")
        if name != "trade_cal" or self.calendars is None or params.get("end_date") != self.signal_day:
            return super().tushare(name, columns, **params)
        # 同轮、同交易所、同区间共用完整日历。错误、缺日、重复和跨轮结果均不缓存。
        key = (tuple(columns), tuple(sorted(params.items())))
        if key in self.calendars:
            return [r.copy() for r in self.calendars[key]]
        rows = super().tushare(name, columns, **params)
        first, last = _date(params["start_date"]), _date(params["end_date"])
        if (len(rows) == (last - first).days + 1
                and len({r["cal_date"] for r in rows}) == len(rows)
                and all(r["exchange"] == params["exchange"] and str(r["is_open"]) in ("0", "1")
                        and first <= _date(r["cal_date"]) <= last for r in rows)
                and any(str(r["is_open"]) == "1" and r["cal_date"] == self.signal_day for r in rows)):
            self.calendars[key] = [r.copy() for r in rows]
        return rows

    def body(self, record, observed):
        pages, total = [], None
        for index in range(1, 9):
            params = dict(art_code=record["art"], client_source="web", page_index=index)
            self._page = index
            data = self.fetch(CONTENT, "公告正文", params=params)["data"]
            _need(data.get("art_code") == record["art"], "正文编号不符")
            title = re.sub(r"<[^>]*>|\s", "", data.get("notice_title") or "").replace("：", ":")
            _need(title and title.split(":", 1)[-1] == record["title"].split(":", 1)[-1], "正文标题不符")
            if ":" in title and ":" in record["title"] and title != record["title"]:
                self._consistent = False
            if data.get("eitime"):
                try:
                    published = _index_time(data["eitime"])
                except (TypeError, ValueError):
                    raise EvidenceError("正文时间待核") from None
                _need(published <= observed, "正文时间待核")
                if record.get("indexed") and published != _index_time(record["indexed"]):
                    self._consistent = False
            if index == 1:
                self._attachments = documents(data, record["art"])
            count = int(data.get("page_size_ch") or data.get("page_size") or 0)
            body = data.get("notice_content")
            if index == 1 and count > 8 and self._audit_info:
                self._identify_audit(record, data, count, body, observed)
            _need(0 < count <= 8 and total in (None, count) and isinstance(body, str)
                  and 0 < len(body) <= 200000 and body not in pages, "正文缺页或重复")
            total = count
            pages.append(body)
            if index == total:
                return "".join(pages)
        raise EvidenceError("正文过长")

    def _identify_audit(self, row, data, count, body, observed):
        """只在原本不支持的超长独立年审上加做核对。正文正常或多附件仍走原流程。"""
        audit = self._audit_info.get("audit") or {}
        match = re.fullmatch(r"([^:]+):(\d{4})年?年度审计报告", row["title"])
        primary = "https://pdf.dfcfw.com/pdf/H2_" + row["art"] + "_1.pdf"
        if (not match or self._attachments != [primary] or not self._consistent
                or not isinstance(body, str) or not 0 < len(body) <= 200000
                or audit.get("opinion") != AUDIT_OK or audit.get("period") != match[2] + "1231"
                or audit.get("disclosed") != row["date"] or self._audit_info.get("identity_conflict")
                or not row.get("indexed") or not data.get("eitime") or not row.get("displayed")
                or not available(row, observed) or str(data.get("notice_date"))[:10].replace("-", "") != row["date"]):
            return
        security = data.get("security")
        if not isinstance(security, list) or len(security) != 1 or not isinstance(security[0], dict):
            return
        aliases = self._audit_info["aliases"]
        if (security[0].get("stock") not in {s[:6] for s in aliases}
                or security[0].get("short_name") != match[1] or issuer(body, aliases) is False):
            return
        self._audit_url = primary
        self._audit_web = dict(count=count, text=body)

    def evidence_text(self, row, observed, aliases, issues):
        """正文不可用时回退同公告 PDF，有附加文档时逐件核验。"""
        self._attachments = None
        self._audit_url = self._audit_web = None
        self._page, self._consistent = 1, True
        batch, art = self.batch, row["art"]
        parts, files, missing = [], [], []
        transient = False
        body_error = ""
        try:
            text = self.body(row, observed)
            if text:
                _need(issuer(text, aliases) is not False, "正文主体不符")
                parts.append(text)
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
            if self.session is None:
                raise
            body_error = type(exc).__name__
            transient = self._page == 1 and (isinstance(exc, TemporaryFetchError) or interrupted(exc))
            if not transient:
                self._consistent = False
            if str(exc) in ("正文编号不符", "正文标题不符", "正文主体不符", "正文时间待核", "附件来源或数量待核"):
                if batch:
                    batch.reject(art)
                issues.append("正文身份或时点待核 " + row["art"])
                return "", []
        if self.session is None:
            return "。".join(parts), []
        urls = self._attachments or documents({}, row["art"])
        primary = "https://pdf.dfcfw.com/pdf/H2_" + row["art"] + "_1.pdf"
        for url in urls:
            # 完整正文等同主附件时避免重复下载。正文缺漏、提示另见附件或停牌日期不明时核原件。
            if (url == primary and parts and len(parts[0]) > 120 and not re.search(
                    "详见附件|见附表|详见附录|略去|以下无正文.{0,8}附件", parts[0])
                    and not (re.search("停牌|现金选择权|配股|吸收合并", row["title"])
                             and not halt_date(parts[0], observed.strftime("%Y%m%d")))):
                continue
            try:
                self._pdf_context = (row, observed)
                content, entry = read_pdf(self, url, aliases)
                files.append(entry)
                parts.append(content)
            except Exception as exc:  # 仅保留编号，不记录第三方异常或原文。
                pdf_error = type(exc).__name__
                transient = transient and interrupted(exc)
                missing.append("公告附件待核 " + art)
                if isinstance(exc, AuditExcerpt) and self._audit_url == url:
                    self.audit_sections[art] = _audit_match(row, self._audit_web, exc, self._audit_info["audit"], aliases)
            finally:
                self._pdf_context = None
        text = "。".join(parts)
        if batch:
            if not parts and transient and missing:
                old = batch.restore(row, aliases, observed)
                if old:
                    self.reused[art] = dict(observed=old.observed, sha256=old.digest,
                                            body_error=body_error, pdf_error=pdf_error)
                    return old.text, [dict(source=url, sha256=sha) for url, sha in old.files]
            elif missing or not self._consistent:
                batch.reject(art)
            else:
                batch.remember(row, aliases, observed, text, files, pdf_only=len(parts) == len(files) == 1)
        if not parts:
            missing.append("公告正文待核 " + art)
        issues.extend(missing)
        return text, files

    def aliases(self, code):
        if not code.endswith(".BJ"):
            return [code]
        if not hasattr(self, "_mapping"):
            rows = self.tushare("bse_mapping", ("o_code", "n_code"))
            pairs = {}
            _need(rows, "北交所代码表为空")
            for row in rows:
                old, new = row["o_code"], row["n_code"]
                _need(all(re.fullmatch(r"\d{6}\.BJ", k) for k in (new, old))
                      and old != new and old not in pairs and new not in pairs, "北交所代码映射冲突")
                pairs[new], pairs[old] = old, new
            self._mapping = pairs
        return [code, self._mapping[code]] if code in self._mapping else [code]


def filings(source, code, signal, buy, observed, issues, aliases=(), releases=None, index_job=None):
    rows = []
    for alias in aliases or [code]:
        try:
            if alias == code and index_job is not None:
                job, indexes = index_job
                try:
                    rows.extend(job.result(timeout=max(0, indexes.until - time.monotonic())))
                finally:
                    # 后续旧代码、正文和附件沿用原限速，不能紧接上一笔索引请求。
                    source.last = max(source.last, indexes.last)
            elif alias == code:
                rows.extend(source.announcement_file(alias, signal, through=buy))
            else:
                # 历史代码可能已停止更新，允许旧索引为空，但不能代替当前代码主索引。
                extra = source.notices(alias, _start(signal), buy)
                for term in HISTORY_TITLES:
                    extra.update(source.notices(alias, HISTORY_START, buy, term))
                rows.extend(extra.values())
        except (EvidenceError, ValueError, TypeError, KeyError):
            issues.append("公告索引待核 " + alias)
    table = _registry()
    batch = getattr(source, "batch", None)
    seen, groups = set(), {}
    for row in rows:
        art, date, title = row["art"], row["date"], row["title"]
        annual = re.search(r"\d{4}年?年度报告(?:全文)?$", title)
        if batch and art in batch.items:
            batch.check(row, aliases or [code], observed)
        if not (annual or annual_update(title) or need_text(title, "") or classify(title) or art in table or any(observations(title))):
            continue
        try:
            at = available(row, observed)
        except EvidenceError:
            issues.append("公告缺少可靠时刻 " + art)
            continue
        if not at:
            continue
        if annual and releases is not None:
            releases.append(dict(art=art, date=date, available_at=at, title=title))
        seen.add(art)
        groups.setdefault((date, title), []).append((row, at))
    today = observed.strftime("%Y%m%d")
    for art, check in table.items():
        if (check["code"] in (aliases or [code]) and check["published"] < today and art not in seen
                and (check["published"] >= _start(signal) or CASE_TITLE.search(check["title"]))):
            issues.append("已核公告未在索引找到 " + art)
    events = []
    # 先处理当晚新披露，之后核历史，避免旧附件挤掉当天新增的风险。
    for (date, title), group in sorted(groups.items(), reverse=True):
        row, at = min(group, key=lambda pair: (pair[0]["art"] not in VERIFIED and pair[0]["art"] not in table,
                                              pair[0]["art"]))
        art = row["art"]
        verified, reference, text = "", "", ""
        if art in table and table[art]["published"] < today:
            rec = table[art]
            _need(rec["code"] in (aliases or [code]) and rec["title"] == title, "公告核实表与索引冲突")
            verified = rec["fact"]
        if art in VERIFIED:
            _need(VERIFIED[art][:3] == (code, date, title), "已核案号与公告不符")
            reference = VERIFIED[art][-1]
        summary = classify(title)
        attachments = []
        if not (verified or reference) and need_text(title, summary[1] if summary else ""):
            try:
                if hasattr(source, "evidence_text"):
                    text, attachments = source.evidence_text(row, observed, aliases or [code], issues)
                else:
                    text = source.body(row, observed)
            except (EvidenceError, ValueError, TypeError, KeyError, AttributeError):
                issues.append("公告正文待核 " + art)
        result = event(code, row, at, text, verified, reference)
        if not result and (text or need_text(title, "")):
            result = dict(art=art, title=title, date=date, available_at=at, actor="正文待核",
                          kind="补充公告", case="", level=0, code=code, verified=False,
                          source="https://pdf.dfcfw.com/pdf/H2_" + art + "_1.pdf", body_checked=bool(text))
        if result:
            result["facts"] = findings(result, text, buy)
            clearance.record_decision(result, text)
            if attachments:
                result["attachments"] = attachments
            if (result["kind"] == "补充公告" and not result["facts"] and not attachments
                    and not result.get("resolution_conflict")):
                result = None
        update = annual_update(title)
        extra = list(observations(title))
        if update:
            extra.append((update[0], 1))
            if result and result["kind"] == "财务异常线索" and not re.search(
                    "资金占用|违规担保|会计差错|追溯调整|监管函|债务逾期|账户.*冻结", title):
                result = None  # 同一条预告仅按报告年度核对，避免原来的泛化标题再次触发。
        for kind, level in extra:
            detail = dict(art=art, title=title, code=code, date=date, available_at=at, kind=kind,
                          actor="公告主体待核", case="", level=level, verified=False, body_checked=False,
                          related_ids=sorted(v[0]["art"] for v in group),
                          source="https://pdf.dfcfw.com/pdf/H2_" + art + "_1.pdf")
            if update and kind == update[0]:
                detail["year"] = update[1]
            events.append(detail)
        if result:
            result["related_ids"] = sorted(v[0]["art"] for v in group)
            if text:
                result["text_sha256"] = hashlib.sha256(text.encode()).hexdigest()
            events.append(result)
    return resolve(events)


def time_sensitive(events, signal, info, notices, issues):
    cutoff = (_date(signal) - dt.timedelta(days=RECENT_DAYS)).strftime("%Y%m%d")
    moves = set()
    sessions = info.get("recent_sessions", [])
    for item in events:
        stamp = item["available_at"].replace("-", "")[:8]
        if item["kind"] == "异动公告":
            if sessions and stamp >= sessions[0]:
                moves.add(stamp)
            elif not sessions and stamp >= cutoff:
                issues.append("异动公告交易日窗口待核")
        elif item["kind"] in ("停产或经营中断待核", "历史关联方及交易补披露", "存单质押事项待核",
                              "资金占用或违规担保待核", "配股或退出事项，核实停复牌日期") and stamp < cutoff:
            item.update(active=0, history_reason="超过近期补充提示窗口")
    info["move_dates"] = sorted(moves)
    if len(moves) >= MOVE_DATES:
        notices.append((1, "近%d个交易日至本轮有%d天异动公告，留意停牌核查" % (MOVE_SESSIONS, len(moves))))
        for item in events:
            if item["kind"] == "异动公告" and item["available_at"].replace("-", "")[:8] in moves:
                item["active"] = 1


def fundamentals(source, code, signal, observed, issues, audit_rows=None):
    today = observed.strftime("%Y%m%d")
    first = _start(signal)
    aliases = [code]

    def load(api, fields, **kwargs):
        try:
            return source.tushare(api, fields, **kwargs)
        except (EvidenceError, ValueError, KeyError, TypeError):
            issues.append(api + " 资料不全")
            return []

    try:
        aliases = source.aliases(code)
    except (EvidenceError, ValueError, KeyError, TypeError):
        issues.append("旧代码待核")
    names, audits, stops = [], [], []
    for alias in aliases:
        names.extend(load("namechange", ("ts_code", "ann_date", "start_date", "name", "change_reason"), ts_code=alias))
        audits.extend(load("fina_audit", ("ts_code", "ann_date", "end_date", "audit_result"),
                           ts_code=alias, start_date=HISTORY_START, end_date=today))
        stops.extend(load("suspend_d", ("ts_code", "trade_date", "suspend_timing", "suspend_type"),
                          ts_code=alias, start_date=first, end_date=signal))
    calendar = load("trade_cal", ("exchange", "cal_date", "is_open"), exchange="SSE", start_date=first, end_date=signal)
    if audit_rows is not None:
        audit_rows.extend(audits)
    notices = []
    data = dict(aliases=aliases)
    try:
        next_day = (observed.date() + dt.timedelta(days=1)).strftime("%Y%m%d")
        active, pending, removed = _name_status(names, next_day)
        if removed and removed > today:
            removed = ""  # 未来生效的撤销标记不能提前冲销今天的风险。
        data.update(active_st=active, pending_st=pending, removed=removed)
        data["effective_lifts"] = clearance.name_history(names, today)
        if any(r.get("ts_code") not in aliases for r in names + audits):
            data["identity_conflict"] = True
            issues.append("年审或简称主体不符，不能解除历史风险")
        if active or pending:
            notices.append((3, "风险警示或退市标记" + ("，预计" + pending + "生效" if pending else "")))
        elif removed:
            notices.append((1, "曾撤销风险警示 " + removed))
    except (EvidenceError, ValueError, TypeError, KeyError):
        issues.append("证券简称待核")
    try:
        # 只用核验日之前已披露的年度报告，同日新增记录只作提示，不能据此解除旧风险。
        history = _audit_history(audits, today)
        year = max(history)
        published, opinion = history[year]
        data["audit"] = dict(period=year, disclosed=published, opinion=opinion)
        if opinion != AUDIT_OK:
            notices.append((3 if opinion in AUDIT_BLOCK else 2, year[:4] + "年审计 " + opinion))
    except (EvidenceError, ValueError, TypeError, KeyError):
        issues.append("年审资料不足，需查年报或招股书")
    for row in audits:
        if row.get("ann_date") == today and row.get("audit_result") != AUDIT_OK:
            notices.append((2, "当日非标准审计意见待核"))
    try:
        days = {row["trade_date"] for row in stops if row["suspend_type"] == "S" and not row["suspend_timing"]}
        data["longest_halt"] = _halt_streak([s for s in stops if s["trade_date"] < signal], calendar, signal)
        sessions = sorted(r["cal_date"] for r in calendar if str(r["is_open"]) == "1")
        if len(sessions) >= MOVE_SESSIONS:
            data["recent_sessions"] = sessions[-MOVE_SESSIONS:]
        data["last_halt"] = max(days, default="")
        if signal in days:
            notices.append((2, "信号日全天停牌，需核实复牌时间"))
        if data["longest_halt"] >= MIN_HALT_DAYS:
            notices.append((1, "近一年曾连续停牌%d个交易日" % data["longest_halt"]))
    except (EvidenceError, ValueError, TypeError, KeyError):
        issues.append("停复牌或交易日历待核")
    return data, notices


def summarize(code, signal, buy, observed, info, notices, events, issues, source=None):
    """保留历史与本轮风险两栏。即使一项资料缺失，也展示其他已发现的线索。"""
    clearance.apply(source, code, buy, observed, info, events, issues)
    for item in events:
        if item.get("clearance") and set(item["facts"]) <= item["clearance"].keys():
            item.update(active=0, history_reason=clearance.CLEARED)
        date = item["available_at"].replace("-", "")[:8]
        kind = item["kind"]
        # 历史停牌或风险警示留档。仅凭过往记录不能断定即将停牌或仍然处于 ST。
        if kind in ("股票停牌公告", "停复牌日期待核") and date < signal:
            if date <= info.get("last_halt", "") or any(
                r["kind"] == "复牌公告" and date < r["available_at"].replace("-", "")[:8] < signal
                for r in events
            ):
                item["active"] = 0
        if kind in ("警示或退市公告", "可能实施警示或退市") and date < info.get("removed", ""):
            item["active"] = 0
        if item["active"] and kind != "异动公告":
            label = (item.get("year") or "") + kind
            if kind == "立案":
                label = "公司立案，尚未匹配同案结案文书"
            if item["case"]:
                label += " " + item["case"]
            if item.get("context"):
                label += "，" + item["context"]
            notices.append((item["active"], label))
    red = exclusions(info, events)
    ordered = sorted(set(notices), key=lambda pair: (-pair[0], pair[1]))
    level = ordered[0][0] if ordered else 0
    return dict(code=code, signal=signal, buy=buy, red=red, observed_at=observed.isoformat(), data=info,
                status="资料不足" if issues else "已核对", level=level,
                grade=LEVELS[level] if level else "资料不足" if issues else "未发现所查线索",
                reasons=[s for _, s in ordered], issues=sorted(set(issues)), events=events)


def inspect_candidate(source, code, signal, buy, observed, *, index_job=None):
    issues, audits, releases = [], [], []
    info, notices = fundamentals(source, code, signal, observed, issues, audits)
    source._audit_info, source.audit_sections = info, {}
    try:
        events = filings(source, code, signal, buy, observed, issues, info["aliases"], releases, index_job)
    except (EvidenceError, ValueError, TypeError, KeyError) as exc:
        issues.append("公告未核全" + ("，" + str(exc) if isinstance(exc, EvidenceError) else ""))
        events = []
    time_sensitive(events, signal, info, notices, issues)
    try:
        review_financials(source, signal, buy, observed, info, notices, events, issues, audits, releases)
    except (EvidenceError, ValueError, KeyError, TypeError, OverflowError):
        issues.append("补充财务证据待核")
    result = summarize(code, signal, buy, observed, info, notices, events, issues, source)
    if source.audit_sections:
        result["audit_sections"] = source.audit_sections.copy()
    if getattr(source, "reused", None):
        result["reused_documents"] = source.reused.copy()
        result["issues"].append("原件临时不可用，已复核同批原件，仍按原时点重试")
        result["status"] = "同批原件复用待重查" if not issues else "资料不足"
    return result
