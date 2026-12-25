"""转发程序只负责核验、归档和凭据。只有正式开仓计划知道风险是否实际改变了开仓。"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import threading
import time
from concurrent.futures import Future
from copy import deepcopy

from qmt_native_phase0.qn_candidate_evidence import ReviewSource, inspect_candidate, summarize
from qmt_native_phase0.qn_c_risk_evidence import BJ, _token
from qmt_native_phase0.qn_state_sink import read_committed_snapshot
from qmt_native_phase0.qn_candidate_backup import recheck
from qmt_native_phase0.qn_candidate_gate import (
    blocked, carry_read, failed, held_at_close, publish, read_with_positions, receipt,
)
from qmt_native_phase0.qn_candidate_documents import DocumentBatch
from qmt_native_phase0.qn_candidate_rules import need_text
from qmt_native_phase0.qn_disclosures import available, classify
from src.c_risk import NIGHT_AT, review_stage
from src.portfolio_ace_m import AC_LEGS, ALL_LEGS, FRAMEWORK_ACE_M_L, L_LEG, M_LEG
from src.suspended_holding import DailySuspensions

M_FILE = "reports/strategy_m/m_signals_recent.json"
L_FILE = "reports/strategy_l/l_signals_recent.json"
FORMAT = 2
RETRY = {"CLOSE": 600, "NIGHT": 600, "PREOPEN": 90}
REVIEW_RULES = 10
WARM_START = "081500"
WARM_STOP = "082700"
WARM_SECONDS = 90
LIMIT = 180
MAX_TRIES = 3
# 盘前到 09:00 还有票没核完就提醒；09:12 截止仍没核完再说明当天不开仓。
ALERT_FROM, ALERT_FINAL, ALERT_UNTIL = "0900", "0912", "0930"
CLEARED_HINT = re.compile("结案|终止调查|行政处罚决定|会计差错更正|追溯调整|撤销[^，。]{0,12}风险警示|"
                          "重整[^，。]{0,12}执行完毕|影响已消除")
CODE = re.compile(r"\d{6}\.(?:SH|SZ|BJ)")
HEADER = re.compile(r"┃ 信号日：(\d{8})(?:；操作日：(\d{8}))?$")
LABELS = {"┃ ① A主策略：": "A", "┃ ② C强势龙头：": "C"}


def now():
    return dt.datetime.now(BJ)


def window(stamp, dates):
    today = stamp.strftime("%Y%m%d")
    past = [day for day in dates if day < today or (day == today and stamp.hour >= 15)]
    if not past:
        return None
    signal = past[-1]
    buy = next((d for d in dates if d > signal), "")
    if not buy:
        return None
    stage = review_stage(signal, buy, stamp.strftime("%Y%m%d%H%M%S"))
    # 08:40 后候选核验仍接受 09:10 截止前的新计划，不延长 C2 的核验窗口。
    if not stage and today == buy and "0840" <= stamp.strftime("%H%M") < "0912":
        stage = "PREOPEN"
    return (signal, buy, stage) if stage else None


def ac_rows(paths, signal, buy):
    """仅识别最新同日、同操作日的计划段。截断、未完成或无法解析与明确无候选分开。"""
    found, active = {}, False
    for path in paths:
        if not path.is_file():
            continue
        with path.open("rb") as stream:
            for line in stream:
                if not line.startswith("┃ ".encode()) or not line.endswith(b"\n"):
                    continue
                text = line.decode("utf-8", "replace").strip()
                if text.startswith("┃ 信号日："):
                    match = HEADER.fullmatch(text)
                    active = bool(match and match[1] == signal and match[2] in (None, buy))
                    if active:
                        found = {}
                    continue
                if not active:
                    continue
                for prefix, leg in LABELS.items():
                    if not text.startswith(prefix):
                        continue
                    part = text[len(prefix):]
                    if part.startswith(("已计算｜候选0只", "不触发｜无候选", "不触发（上游策略占用）",
                                        "不触发（未生成正式计划）")):
                        found[leg] = []
                        continue
                    item = re.search(r"｜(?:候选|第一名) (\d{6}\.(?:SH|SZ|BJ))(?:\s+([^｜\s]+))?(?:$|[｜\s])", part)
                    if item:
                        found[leg] = [(item[1], item[2] or "")]
                    else:
                        found.pop(leg, None)
    return found


def rolling(raw, leg, signal, buy):
    data = json.loads(raw.decode("utf-8-sig"))
    rows = data.get("signals") if isinstance(data, dict) else data
    matches = [r for r in rows if r.get("signal_date") == signal]
    if len(matches) != 1:
        raise ValueError("信号缺失或重复")
    row = matches[0]
    if row.get("strategy_leg") != leg or row.get("planned_buy_date") != buy:
        raise ValueError("策略或计划日不符")
    if row.get("status") == "NO_CANDIDATE" and not row.get("ts_code") and not row.get("candidates"):
        return []
    if row.get("status") != "SIGNAL_READY":
        raise ValueError("计划状态无效")
    items = row["candidates"] if leg == M_LEG else [row]
    stocks = [(r["ts_code"], str(r.get("name") or "")) for r in items]
    if (not stocks or len({s for s, _ in stocks}) != len(stocks) or any(not CODE.fullmatch(s) for s, _ in stocks)
            or (leg == M_LEG and any(r.get("rank") != i for i, r in enumerate(items, 1)))):
        raise ValueError("候选代码或顺位无效")
    return stocks


def roster(root, base, signal, buy, stamp, cache, read=read_committed_snapshot):
    log_dir = root / "reports/qmt_native"
    today = stamp.strftime("%Y%m%d")
    # 信号日后跨周末仍可能发生收盘数据重算。只重读变化的日志。
    try:
        paths = sorted(p for p in log_dir.glob("XtClient_FormulaOutput_????????.log")
                       if signal <= p.stem[-8:] <= today)
        key = (signal, buy, [(p.name, p.stat().st_mtime_ns, p.stat().st_size) for p in paths])
        if cache.get("key") != key:
            cache.update(ac=ac_rows(paths, signal, buy), key=key)
        rows = cache["ac"].copy()
    except OSError:
        rows = {}
    held = {}
    for leg in ALL_LEGS:
        if leg in AC_LEGS:
            continue
        try:
            if leg == M_LEG:
                saved, files = read_with_positions(read, base / "state/live", M_FILE)
                held = held_at_close(saved, files, signal, stamp, buy, DailySuspensions(root / "data/raw"))
                when = dt.datetime.fromisoformat(saved)
                if when.tzinfo:
                    when = when.astimezone(BJ)
                if not signal + "1500" <= when.strftime("%Y%m%d%H%M") <= stamp.strftime("%Y%m%d%H%M"):
                    continue
                raw = files[M_FILE]
            else:
                raw = (root / L_FILE).read_bytes()
            rows[leg] = rolling(raw, leg, signal, buy)
        except Exception:  # 单个来源损坏，按缺资料留档，其他策略继续检查。
            rows.pop(leg, None)
    # 持仓只缩小此次取证范围，不改候选或计划。持仓变化时 run 会重读、作废旧批次。
    try:
        config = json.loads((root / "config/config.json").read_text(encoding="utf-8-sig"))
        if not isinstance(config, dict):
            config = {}
    except (OSError, ValueError):
        config = {}  # 框架不明时不据此跳过可能开仓的标的。
    paired = config.get("portfolio_framework") == FRAMEWORK_ACE_M_L
    occupied = set().union(*held.values())
    picks = {}
    for leg in ALL_LEGS:
        if (leg in AC_LEGS and "ACE" in held) or leg in held:
            continue
        if leg == M_LEG and paired and "ACE" in held:
            continue
        if leg not in AC_LEGS:
            settings = config.get("strategy_" + leg.lower())
            if isinstance(settings, dict) and settings.get("enabled") is False:
                continue
        for rank, (code, name) in enumerate(rows.get(leg, []), 1):
            if (leg == L_LEG or (leg == M_LEG and paired)) and code in occupied:
                continue
            item = picks.setdefault(code, dict(name=name, legs=[]))
            item["legs"].append(leg if rank == 1 else "M递补%d" % rank)
    return picks, [leg for leg in ALL_LEGS if leg not in rows]


def save(path, row):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(row, ensure_ascii=False, sort_keys=True, indent=2), encoding="utf-8")
    os.replace(temp, path)


def load(path):
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("format") == FORMAT:
                return data
        except (OSError, ValueError):
            return {}
    return {}


def overnight(source, code, stamp):
    """只补取信号日晚间核验窗口开启后新公开的相关材料，不产生结论。"""
    batch = source.batch
    signal, buy = batch.period
    aliases = source.aliases(code)
    start = dt.datetime.strptime(signal + NIGHT_AT, "%Y%m%d%H%M%S").replace(tzinfo=BJ)
    rows = {}
    for alias in aliases:
        for art, row in source.notices(alias, signal, buy).items():
            if art != row["art"] or (art in rows and rows[art] != row):
                batch.reject(art)
                batch.failures[code] = "新增索引冲突"
                continue
            rows[art] = row
    for row in sorted(rows.values(), key=lambda r: r["date"], reverse=True):
        if source.until - time.monotonic() <= 1:
            batch.failures[code] = "新增核验时间不足"
            break
        title = row["title"]
        kind = classify(title)
        if not need_text(title, kind[1] if kind else ""):
            continue
        if not batch.check(row, aliases, stamp) or row["art"] in batch.items:
            continue
        if available(row, start):
            continue
        issues = []
        source.evidence_text(row, stamp, aliases, issues)
        if issues or row["art"] not in batch.items:
            batch.failures[code] = "新增原件未核全"
        else:
            batch.added.setdefault(code, []).append(row["art"])


def _warm_window(buy, stamp):
    when = stamp.astimezone(BJ).strftime("%Y%m%d%H%M%S")
    return buy + WARM_START <= when < buy + WARM_STOP


def _public_token(root):
    try:
        return _token(root)
    except (OSError, UnicodeError):
        return ""  # 凭据不可读仍检查公开公告，各项缺口单独留档。


def prefetch(root, picks, batch, clock):
    """夜间轮次完成后的空闲轮询。每个候选仅尝试一次，失败仍由原盘前流程正式核验。"""
    signal, buy = batch.period
    if not _warm_window(buy, clock()):
        return
    todo = sorted(set(picks) - batch.warmed)
    if not todo:
        return
    import requests
    deadline = time.monotonic() + WARM_SECONDS
    with requests.Session() as session:
        session.trust_env = False
        source = ReviewSource(session, _public_token(root))
        source.bind(batch, signal, buy)
        for code in todo:
            seen = clock()
            if deadline - time.monotonic() <= 1 or not _warm_window(buy, seen):
                break
            batch.warmed.add(code)
            source.until = min(deadline, time.monotonic() + 30)
            try:
                overnight(source, code, seen)
            except Exception as exc:
                batch.failures[code] = type(exc).__name__


# 每次仍只核一只，两个独立来源并行。限制底层网络超时后尚未退出的工作线程数。
STOCK_SECONDS = 75
_SLOTS = threading.BoundedSemaphore(4)


def _bounded_job(fn, *args):
    if not _SLOTS.acquire(blocking=False):
        raise TimeoutError("核验资源仍被占用")
    job = Future()

    def work():
        try:
            job.set_result(fn(*args))
        except Exception as exc:  # 取证层统一把失败转为本票待核，绝不签发成功凭据。
            job.set_exception(exc)
        finally:
            _SLOTS.release()

    try:
        threading.Thread(target=work, name="candidate-evidence", daemon=True).start()
    except Exception:
        _SLOTS.release()
        raise
    return job


def _fetch_one(code, signal, buy, seen, deadline, token, batch, calendars, last):
    import requests

    def index():
        with requests.Session() as public:
            public.trust_env = False
            indexes.session = public
            return indexes.announcement_file(code, signal, through=buy)

    with requests.Session() as session:
        session.trust_env = False
        source, indexes = ReviewSource(session, token), ReviewSource(None, "")
        source.until = indexes.until = deadline
        source.last = indexes.last = last
        source.calendars = calendars
        source.bind(batch, signal, buy)
        job = _bounded_job(index)
        result = inspect_candidate(source, code, signal, buy, seen, index_job=(job, indexes))
        return result, max(indexes.last, source.last)


def collect(root, names, signal, buy, stage, prior, clock, batch=None):
    """一票超时不阻塞后票。盘后同批顺序复用已核原件，迟到的回复不能写入当前缓存。"""
    token = _public_token(root)
    stocks, done, calendars, last = {}, {}, {}, 0.0
    until = time.monotonic() + LIMIT
    if prior.get("stage") == stage:
        done = {k: v for k, v in prior.get("stocks", {}).items() if not v["issues"]}
    for code in sorted(names, key=lambda k: k in prior.get("stocks", {}) and
                       prior["stocks"][k]["issues"] != ["本轮取证时间不足"]):
        if code in done:
            stocks[code] = dict(done[code], **names[code])
            continue
        seen = clock()
        deadline = min(until, time.monotonic() + STOCK_SECONDS)
        if deadline - time.monotonic() <= 1:
            reason = "本轮取证时间不足"
        else:
            try:
                local, days = deepcopy(batch), deepcopy(calendars)
                job = _bounded_job(_fetch_one, code, signal, buy, seen, deadline, token, local, days, last)
                result, last = job.result(timeout=max(0, deadline - time.monotonic()))
                if time.monotonic() >= deadline:
                    raise TimeoutError("本票取证超时")
                if batch is not None:
                    batch.__dict__.update(vars(local))
                calendars = days
                stocks[code] = dict(result, **names[code])
                if not token:
                    stocks[code]["issues"].insert(0, "缺少核验资料凭据")
                continue
            except Exception as exc:  # 不记录响应内容或令牌。隔离超时任务，后票沿用原请求间隔。
                last = time.monotonic()
                reason = "取证异常 " + type(exc).__name__
        stocks[code] = dict(summarize(code, signal, buy, seen, {}, [], [], [reason]), **names[code])
    return stocks


def rescue(folder, stocks, old, picks, signal, buy, clock):
    """盘前东方财富没核成的票：先沿用本时段已经拿到的许可，再用巨潮资讯核对。都不满足就照旧待核、继续重试。"""
    kept = old.get("stocks", {}) if old.get("stage") == "PREOPEN" and old.get("picks") == picks else {}
    for code, item in picks.items():
        stock = stocks[code]
        # “公告未核全”是证据互相矛盾，不是断网，不走备用来源。
        if not blocked(stock, code) or stock["red"] or any(s.startswith("公告未核全") for s in stock["issues"]):
            continue
        before = kept.get(code)
        if before and not blocked(before, code) and not before["red"]:
            stocks[code] = before
            continue
        result, note = recheck(folder, code, item, signal, buy, clock(), stock, REVIEW_RULES)
        if result:
            stocks[code] = result
        else:
            stock["backup_note"] = note


def unfinished(report, picks):
    """没有凭据的候选：整票没核成，或立案、处罚等公告没读到原文。其它正文或附件待核、已有凭据的不算。"""
    covered = (report.get("receipt") or {}).get("covered") or {}
    return [code for code in picks if code not in covered]


def _notice_l_result(root, signal, buy, stamp):
    """只供第二轮通知。只承接当日已完成对账的正式首选，空字符串表示明确无候选。"""
    try:
        path = (root / L_FILE).parent / "l_reconciliation" / (signal + ".json")
        audit = json.loads(path.read_bytes())
        when = dt.datetime.fromisoformat(audit["reconciled_at"])
        code = audit["tushare_first"]
        if (audit["signal_date"] == signal and audit["planned_buy_date"] == buy
                and audit["status"] in ("MATCHED", "MISMATCH")
                and when.tzinfo and when <= stamp and when.astimezone(BJ).strftime("%Y%m%d") >= signal
                and (audit["changed_candidates"] is False or audit["plan_replaced"] is True)
                and (code == "" or CODE.fullmatch(code))):
            return code
    except (KeyError, OSError, TypeError, ValueError):
        return None  # 缺失、损坏或仍在更正时不宣称双源已核完。
    return None


def _send_receipt(root, report, cache, stamp, writer):
    data = report["receipt"]
    result = _notice_l_result(root, data["signal"], data["buy"], stamp)
    key = report["checked"], result
    if cache.get("sent") != key:
        # 龙虎榜晚于风险核验时只补传对账状态，不能把原有核验时刻改成现在。
        writer(dict(data, notice_l_result=result))
        cache["sent"] = key


def run(root, base, period, dates, cache, clock=now, read=roster, gather=None, writer=None):
    signal, buy, stage = period
    folder = root / "reports/candidate_risk" / signal
    path = folder / "latest.json"
    old = load(path)
    stamp = clock()
    picks, missing = read(root, base, signal, buy, stamp, cache)
    batch = cache.get("documents")
    if batch is None or batch.period != (signal, buy):
        batch = cache["documents"] = DocumentBatch(signal, buy)
    if old.get("buy") != buy or old.get("signal") != signal or (writer and old.get("readonly")):
        old = {}
    same = (old.get("rules") == REVIEW_RULES and old.get("stage") == stage
            and old.get("picks") == picks and old.get("missing") == missing)
    attempts = old.get("attempt", 1) if same else 0
    # 整票没核成就没有许可，所以不受次数限制：盘后、夜间每 10 分钟，盘前每 90 秒，盘前一直试到 09:12 截止。
    # 只差原文没读到的，盘后、夜间仍最多 3 次（扫描件重试也读不出），盘前才一直试。
    left = [code for code in unfinished(old, picks) if stage == "PREOPEN" or failed(old["stocks"][code], code)
            ] if same and attempts >= MAX_TRIES else []
    if same and ((attempts >= MAX_TRIES and not left) or not any(v["issues"] for v in old["stocks"].values())
                 or stamp.timestamp() - old["checked"] < RETRY[stage]):
        if stamp.timestamp() - cache.get("retry", 0) >= 60:
            cache["retry"] = stamp.timestamp()
            if writer:
                _send_receipt(root, old, cache, stamp, writer)
        if stage == "NIGHT" and writer and picks:
            prefetch(root, picks, batch, clock)
        return
    # 规则升级不能跳过新核验。旧凭据仍交给 receipt 逐项承接。
    prior = old if old.get("rules") == REVIEW_RULES else {}
    # 加试只查没核成的票，已核成的沿用本时段结果，不占用取证时间，也不会因一次断网丢掉凭据。
    names = {code: picks[code] for code in left} if left else picks
    if gather is None:
        stocks = collect(root, names, signal, buy, stage, prior, clock, batch)
    else:
        stocks = gather(root, names, signal, buy, stage, prior, clock)
    if left:
        stocks = {code: stocks.get(code) or old["stocks"][code] for code in picks}
    carry_read(stocks, prior)
    if stage == "PREOPEN":
        rescue(folder, stocks, prior, picks, signal, buy, clock)
    end = clock()
    if window(end, dates) != period or read(root, base, signal, buy, end, cache) != (picks, missing):
        return  # 换批或数据源更正，下一轮按新输入核实。
    report = dict(format=FORMAT, rules=REVIEW_RULES, signal=signal, buy=buy, stage=stage, checked=end.timestamp(),
                  checked_at=end.isoformat(), attempt=attempts + 1, readonly=writer is None, stocks=stocks, missing=missing, picks=picks)
    if stage == "PREOPEN" and batch.warmed:
        report["overnight"] = dict(attempted=sorted(batch.warmed), added=batch.added, failures=batch.failures)
    report["receipt"] = receipt(report, old)
    # 仅供通知区分“允许列入预案”和“证据完整”。不参与红线、解除判断或交易授权。
    report["receipt"]["notice_issues"] = sorted(k for k, v in stocks.items() if v["issues"])
    report["receipt"]["notice_exhausted"] = attempts + 1 >= MAX_TRIES
    save(folder / (stage + "_" + end.strftime("%Y%m%d%H%M%S%f") + ".json"), report)
    save(path, report)
    if writer:
        _send_receipt(root, report, cache, end, writer)
    cache["retry"] = end.timestamp()


def _opening(picks):
    """今天真会用到的票。M 递补不算；ACE 有计划时 M 不开仓，也不算。"""
    ace = any(set(item["legs"]) & set(AC_LEGS) for item in picks.values())
    result = {}
    for code, item in picks.items():
        legs = [leg for leg in item["legs"] if leg in ALL_LEGS and not (leg == M_LEG and ace)]
        if legs:
            result[code] = "%s %s（%s）" % ("/".join(legs), item.get("name") or code, code)
    return result


def _push_once(path, state, key, push, title, body):
    if not state.get(key) and push(title, body, True):
        state.update({key: True, "format": FORMAT})
        save(path, state)


def alert_unfinished(root, dates, stamp, push):
    """公告没核完会让当天不开仓，必须单独提醒。每种情况一天一次，推送失败下一分钟再试。"""
    day, hhmm = stamp.strftime("%Y%m%d"), stamp.strftime("%H%M")
    past = [d for d in dates if d < day]
    if day not in dates or not past or not ALERT_FROM <= hhmm < ALERT_UNTIL:
        return
    folder = root / "reports/candidate_risk" / past[-1]
    report, path = load(folder / "latest.json"), folder / "unfinished_alert.json"
    state, final = load(path), hhmm >= ALERT_FINAL
    if (report.get("signal"), report.get("buy")) != (past[-1], day):
        names, reason = ["今天的候选"], "核验没有运行"
    else:
        picks = report.get("picks") or {}
        opening = _opening(picks)
        done = report.get("stage") == "PREOPEN"
        left = [code for code in (unfinished(report, picks) if done else picks) if code in opening]
        if not left:
            if state.get("late") and not state.get("final"):
                red = report["receipt"]["red"]
                text = "；".join(opening[c] + ("核出风险，不开仓" if c in red else "已核完，按原计划执行") for c in opening)
                _push_once(path, state, "recovered", push, "✅ 候选公告已核完", (text or "今天没有待开仓的候选") + "。")
            return
        names = [opening[code] for code in left]
        stock = report["stocks"].get(left[0]) or {}
        reason = "盘前核验没有完成"
        if done:
            lost = ["《%s》没读到原文" % title for title in (stock.get("unread") or {}).values()]
            why = failed(stock, left[0]) if stock else []
            reason = "已试%d次，%s" % (report.get("attempt", 0), (why or lost or stock.get("issues") or [reason])[0])
            if stock.get("backup_note"):
                reason += "；备用来源也没放行，" + stock["backup_note"]
    text = "、".join(names) + "：" + reason + "。"
    if final:
        _push_once(path, state, "final", push, "⛔ 公告没核完，今天不开仓",
                   text + "到 09:12 截止仍没核完，按规则不买；卖出不受影响。")
    else:
        _push_once(path, state, "late", push, "⚠️ 公告还没核完，今天可能不开仓",
                   text + "系统会一直重试到 09:12，核完照常开仓。")


def cleared_hints(stock):
    """红色原因之后，公司又发过可能表示风险已解除的公告。只提示去核对原件，不据此放行。"""
    red = [e for e in stock.get("events", []) if e.get("red") and e.get("active")]
    if not red or not stock.get("red"):
        return []
    first = min(e["date"] for e in red)
    known = {e["art"] for e in red}
    later = [e for e in stock["events"] if e["date"] > first and e["art"] not in known
             and e.get("actor") == "公司" and CLEARED_HINT.search(e["title"])]
    return [e["title"] for e in sorted(later, key=lambda e: e["date"], reverse=True)[:2]]


def alert_cleared(root, dates, stamp, push):
    """收盘后、夜间提示一次，留出时间在次日盘前核对原件并登记解除依据。"""
    period = window(stamp, dates)
    if not period or period[2] == "PREOPEN":
        return
    folder = root / "reports/candidate_risk" / period[0]
    report, path = load(folder / "latest.json"), folder / "cleared_hint.json"
    if (report.get("signal"), report.get("buy")) != period[:2]:
        return
    state = load(path)
    for code, name in _opening(report.get("picks") or {}).items():
        stock = report["stocks"].get(code) or {}
        titles = cleared_hints(stock)
        if titles:
            _push_once(path, state, code, push, "🔎 候选被公告风险排除，可能已解除",
                       "%s：%s。之后又有《%s》。请发给 Claude 核对原件，次日 08:30 前登记解除依据才能开仓；不处理就不开仓。"
                       % (name, "、".join(stock["red"]), "》《".join(titles)))


def alert_unread(root, dates, stamp, push):
    """夜间试满仍没读到立案、处罚等公告的原文，当晚提示一次，留出时间核对原件并登记。"""
    period = window(stamp, dates)
    if not period or period[2] != "NIGHT":
        return
    folder = root / "reports/candidate_risk" / period[0]
    report, path = load(folder / "latest.json"), folder / "unread_alert.json"
    if (report.get("signal"), report.get("buy"), report.get("stage")) != period or report.get("attempt", 0) < MAX_TRIES:
        return
    state, red = load(path), report["receipt"]["red"]
    for code, name in _opening(report.get("picks") or {}).items():
        stock = report["stocks"][code]
        lost = stock.get("unread") or {}
        if not lost or code in red:
            continue
        # 登记只认买入日之前落款的公告，当天新发的只能等系统读到。
        fresh = any(e["art"] in lost and e["date"] >= period[1] for e in stock["events"])
        _push_once(path, state, code, push, "🔎 候选有风险公告没读到原文，明天可能不开仓",
                   "%s：《%s》的网页和 PDF 都读不出来。盘前会接着试，读到且没有风险照常开仓，一直读不到就不开仓。%s"
                   % (name, "》《".join(list(lost.values())[:2]),
                      "" if fresh else "也可以发给 Claude 核对原件，08:30 前登记。"))


def tick(root, base, runner, dates, log, clock=now, thread=threading.Thread, push=None):
    """沿用原有轮询，无常驻线程。单轮网络和通知失败不会卡住转发主循环。"""
    previous = runner.get("risk_worker")
    if previous is not None and previous.is_alive():
        return
    stamp = clock()
    period = window(stamp, dates)
    if not period and not (push and ALERT_FROM <= stamp.strftime("%H%M") < ALERT_UNTIL):
        return

    def task():
        if period:
            try:
                run(root, base, period, dates, runner.setdefault("risk_cache", {}), clock, writer=publish)
            except Exception as exc:
                log("候选风险核验或凭据写入异常 " + type(exc).__name__)
        for alert in (alert_unfinished, alert_cleared, alert_unread) if push else ():
            try:
                alert(root, dates, clock(), push)
            except Exception as exc:
                log("候选公告提醒异常 " + type(exc).__name__)

    worker = thread(target=task, name="candidate-review", daemon=True)
    runner["risk_worker"] = worker
    worker.start()
