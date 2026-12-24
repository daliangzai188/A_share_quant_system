"""东方财富公告目录连不上时，盘前改用巨潮资讯核对（2026-12-24 用户要求：审核安全的票不能因为一个网站断线被卡住）。

巨潮资讯是证监会指定的披露网站。以下条件全部满足才放行，任何一条不满足都照旧待核、继续重试：
1. 同一信号日、同一买入日，这只票之前有一轮用东方财富完整核过，策略相同，没有红色风险；
2. 巨潮完整列出了那一轮前几天到买入日的全部公告；
3. 其中没有那一轮没见过、又需要核对的公告（立案、处罚、停牌、退市、重整、风险提示、年报审计等）。
这里不判断新公告的内容。出现新的相关公告就不放行，等东方财富恢复后按原流程核。
候选公告复核用 recheck，C 策略自己的公告核验用 recheck_c，放行条件相同。

手动检查巨潮通不通（只读）：python -m qmt_native_phase0.qn_candidate_backup 301119.SZ
"""
from __future__ import annotations

import datetime as dt
import json
import re
import sys
import time
from copy import deepcopy

from qmt_native_phase0.qn_candidate_gate import blocked
from qmt_native_phase0.qn_candidate_rules import need_text
from qmt_native_phase0.qn_c_risk_evidence import BJ, _classify, _fresh_kind, title_key
from qmt_native_phase0.qn_disclosures import classify

SITE = "https://www.cninfo.com.cn/new/"
COLUMN = {"SZ": "szse", "SH": "sse"}  # 北交所改过代码，两边对不上，不支持。
LOOKBACK = 3
PAGE = 30
MAX_PAGES = 10
SECONDS = 40
C_SECONDS = 30  # C 的取证进程满 120 秒会被结束，前面取数最多已用 75 秒。
TIMEOUT = 8
TRIES = 2
PAUSE = 0.6
REPORTS = re.compile("年度报告|年报|审计报告")


class BackupError(Exception):
    pass


def _need(flag, message):
    if not flag:
        raise BackupError(message)


def last_complete(folder, code, legs, signal, buy, rules):
    """同一批次最近一轮由东方财富完整核过、允许开仓的结果。没有，或之后核出过红色风险，都返回空。"""
    wanted = {"M" if leg.startswith("M递补") else leg for leg in legs}
    paths = [p for p in folder.glob("*_*.json") if p.stem.split("_")[0] in ("CLOSE", "NIGHT", "PREOPEN")]
    for path in sorted(paths, key=lambda p: p.stem.split("_", 1)[1], reverse=True):
        try:
            report = json.loads(path.read_text(encoding="utf-8"))
            if (report["signal"], report["buy"], report["rules"]) != (signal, buy, rules):
                continue
            stock = report["stocks"].get(code)
            if code in report["receipt"]["red"] or (stock and stock["red"]):
                return None
            if (stock and not stock.get("backup") and not blocked(stock, code)
                    and isinstance(stock.get("recent_titles"), list)
                    and wanted <= set(report["receipt"]["covered"].get(code, []))):
                return stock
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue  # 单份留档损坏时看更早的一份，仍须满足全部条件。
    return None


def _post(session, path, until, **data):
    """偶尔响应慢，超时只重试一次。其他错误直接按没核成处理。"""
    for left_tries in range(TRIES - 1, -1, -1):
        left = until - time.monotonic()
        _need(left > 1, "巨潮核对超时")
        time.sleep(PAUSE)
        try:
            with session.request("POST", SITE + path, data=data, allow_redirects=False,
                                 timeout=min(TIMEOUT, left)) as response:
                _need(response.status_code == 200, "巨潮未返回有效响应")
                return response.json()
        except OSError:
            if not left_tries:
                raise


def listing(session, code, first, last, until):
    """巨潮在这段日期内的全部公告 [(日期, 标题)]。条数对不上、串了别的股票都不算完整。"""
    _need(code[-2:] in COLUMN, "巨潮核对不支持北交所")
    found = _post(session, "information/topSearch/query", until, keyWord=code[:6], maxNum=10)
    orgs = {r["orgId"] for r in found if r.get("code") == code[:6] and r.get("category") == "A股"}
    _need(len(orgs) == 1, "巨潮没有唯一对应的股票")
    result, seen = [], set()
    for page in range(1, MAX_PAGES + 1):
        data = _post(session, "hisAnnouncement/query", until, pageNum=page, pageSize=PAGE, column=COLUMN[code[-2:]],
                     tabName="fulltext", stock=code[:6] + "," + min(orgs), seDate=first + "~" + last,
                     isHLtitle="false")
        total, rows = data["totalAnnouncement"], data["announcements"] or []
        for row in rows:
            _need(row["secCode"] == code[:6] and row["announcementId"] not in seen and title_key(row["announcementTitle"]),
                  "巨潮公告主体或编号异常")
            seen.add(row["announcementId"])
            when = dt.datetime.fromtimestamp(row["announcementTime"] / 1000, BJ).strftime("%Y%m%d")
            _need(first.replace("-", "") <= when <= last.replace("-", ""), "巨潮公告日期异常")
            result.append((when, row["announcementTitle"]))
        if not data["hasMore"]:
            _need(len(result) == total, "巨潮公告条数不符")
            return result
    raise BackupError("巨潮公告过多")


def related(title):
    """两道正式核验里会打开正文或可能判红的标题，再加年报和审计报告。宁可多拦，不能漏。"""
    return bool(classify(title) or need_text(title, "") or REPORTS.search(title) or _classify(title) or _fresh_kind(title))


def query(code, first, last, session=None, seconds=SECONDS):
    until = time.monotonic() + seconds
    if session is not None:
        return listing(session, code, first.isoformat(), last.isoformat(), until)
    import requests
    with requests.Session() as public:
        public.trust_env = False
        return listing(public, code, first.isoformat(), last.isoformat(), until)


def compare(code, signal, buy, seen, base, reason, session, seconds=SECONDS):
    """巨潮没有上一轮没见过的相关公告时返回留档说明，否则报错。"""
    day = dt.datetime.strptime(signal, "%Y%m%d").date() - dt.timedelta(days=LOOKBACK)
    rows = query(code, day, dt.datetime.strptime(buy, "%Y%m%d").date(), session, seconds)
    # 日期和标题都相同才算上一轮看过，新发的同名公告不能当成旧公告。
    known = set(seen)
    fresh = [title for when, title in rows if when + " " + title_key(title) not in known]
    hits = [title for title in fresh if related(title)]
    _need(not hits, "巨潮有新的相关公告：" + "、".join(hits[:2]))
    return dict(source="巨潮资讯", base=base, notices=len(rows), new=len(fresh), reason=reason)


FAILURES = (BackupError, OSError, ValueError, KeyError, TypeError, AttributeError)
PASSED = "已用巨潮资讯核对，上一轮之后没有新的相关公告"


def _why(exc):
    return str(exc) if isinstance(exc, BackupError) else "巨潮核对异常 " + type(exc).__name__


def recheck(folder, code, item, signal, buy, observed, current, rules, session=None):
    """返回 (可直接放进本轮报告的结果, 说明)。不能放行时结果为空。"""
    try:
        _need(not current.get("red"), "本轮已有红色风险")
        base = last_complete(folder, code, item["legs"], signal, buy, rules)
        _need(base is not None, "没有同一批次的完整核验")
        note = compare(code, signal, buy, base["recent_titles"], base["observed_at"],
                       list(current.get("issues", []))[:3], session)
    except FAILURES as exc:
        return None, _why(exc)
    return dict(deepcopy(base), **dict(item, observed_at=observed.astimezone(BJ).isoformat(), backup=note)), PASSED


def last_complete_c(folder, req):
    """C 策略同一请求最近一轮由东方财富完整核过、可以开仓的结论。任何一轮排除过都返回空。"""
    from src.c_risk_history import checked_decision
    name, best = req["signal_date"] + "_" + req["code"], None
    for path in [folder / (name + ".json")] + sorted((folder / "rounds").glob(name + "_*.json")):
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
            if any(row.get(k) != v for k, v in req.items()):
                continue
            decision = checked_decision(row)
            if "BLOCK" in (row["decision"], (row.get("prior") or {}).get("decision")):
                return None
            if (decision in ("NORMAL", "LIMIT") and not row.get("backup")
                    and isinstance(row["facts"].get("recent_titles"), list)
                    and (best is None or row["facts"]["observed_at"] > best["facts"]["observed_at"])):
                best = row
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue  # 单份留档损坏时看其他几轮，仍须满足全部条件。
    return best


def recheck_c(folder, req, observed, current, session=None):
    """C 策略盘前核验没取到资料时用。只沿用同一批次已核过的分级，不会放宽。"""
    from src.c_risk_history import classification
    try:
        base = last_complete_c(folder, req)
        _need(base is not None, "没有同一批次的完整核验")
        facts = deepcopy(base["facts"])
        note = compare(req["code"], req["signal_date"], req["planned_buy_date"], facts["recent_titles"],
                       facts["observed_at"], [current["reason"]], session, C_SECONDS)
        facts["observed_at"] = observed.astimezone(BJ).isoformat()
        # 更早一轮更严的结论由 collect 保留，这里只给出这一轮证据自己的分级。
        return dict(code=req["code"], signal_date=req["signal_date"], decision=classification(facts["flags"]),
                    reason=base["reason"], facts=facts, same_day_alerts=base.get("same_day_alerts", []), backup=note), PASSED
    except FAILURES as exc:
        return None, _why(exc)


def main(argv):
    code, today = argv[1], dt.datetime.now(BJ).date()
    rows = query(code, today - dt.timedelta(days=10), today + dt.timedelta(days=1))
    print("巨潮正常：%s 近10天公告%d条，其中要核对的%d条" % (code, len(rows), sum(related(t) for _, t in rows)))
    for when, title in rows:
        print("  %s %s%s" % (when, title, "  ←要核对" if related(title) else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
