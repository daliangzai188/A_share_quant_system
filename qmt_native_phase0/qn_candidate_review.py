"""转发程序只负责核验、归档和凭据。只有正式开仓计划知道风险是否实际改变了开仓。"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait

from qmt_native_phase0.qn_candidate_evidence import ReviewSource, inspect_candidate, summarize
from qmt_native_phase0.qn_c_risk_evidence import BJ, _token
from qmt_native_phase0.qn_state_sink import read_committed_snapshot
from qmt_native_phase0.qn_candidate_gate import publish, receipt
from qmt_native_phase0.qn_candidate_documents import DocumentBatch
from qmt_native_phase0.qn_candidate_rules import need_text
from qmt_native_phase0.qn_disclosures import available, classify
from src.c_risk import NIGHT_AT, review_stage
from src.portfolio_ace_m import AC_LEGS, ALL_LEGS, M_LEG

M_FILE = "reports/strategy_m/m_signals_recent.json"
L_FILE = "reports/strategy_l/l_signals_recent.json"
FORMAT = 2
RETRY = {"CLOSE": 600, "NIGHT": 600, "PREOPEN": 90}
REVIEW_RULES = 5
WARM_START = "081500"
WARM_STOP = "082700"
WARM_SECONDS = 90
LIMIT = 180
MAX_TRIES = 3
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
                    if part.startswith(("已计算｜候选0只", "不触发｜无候选")):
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
    for leg in ALL_LEGS:
        if leg in AC_LEGS:
            continue
        try:
            if leg == M_LEG:
                saved, files = read(str(base / "state/live"), (M_FILE,))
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
    picks = {}
    for leg in ALL_LEGS:
        for rank, (code, name) in enumerate(rows.get(leg, []), 1):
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


def collect(root, names, signal, buy, stage, prior, clock, batch=None):
    """同股只查一次。失败重试时先处理上轮未覆盖的标的，不重复抓取已完成的股票。"""
    import requests
    token = _public_token(root)
    stocks, done = {}, {}
    until = time.monotonic() + LIMIT
    if prior.get("stage") == stage:
        done = {k: v for k, v in prior.get("stocks", {}).items() if not v["issues"]}
    with requests.Session() as session, requests.Session() as public, ThreadPoolExecutor(max_workers=1) as executor:
        session.trust_env = False
        public.trust_env = False
        source = ReviewSource(session, token)
        indexes = ReviewSource(public, "")
        source.calendars = {}
        for code in sorted(names, key=lambda k: k in prior.get("stocks", {}) and
                           prior["stocks"][k]["issues"] != ["本轮取证时间不足"]):
            if code in done:
                stocks[code] = dict(done[code], **names[code])
                continue
            seen = clock()
            source.until = min(until, time.monotonic() + 75)
            if source.until - time.monotonic() <= 1:
                reason = "本轮取证时间不足"
            else:
                try:
                    source.bind(batch, signal, buy)
                    # 同一只票的两个独立来源可同时取，逐票仍串行。当前轮未收齐前绝不发布凭据。
                    indexes.until = source.until
                    indexes.last = max(indexes.last, source.last)
                    job = executor.submit(indexes.announcement_file, code, signal, through=buy)
                    try:
                        result = inspect_candidate(source, code, signal, buy, seen, index_job=(job, indexes))
                    finally:
                        # 即便基本面查询异常，也等本票索引结束再处理下一只，不能串批。
                        wait([job])
                        source.last = max(indexes.last, source.last)
                    stocks[code] = dict(result, **names[code])
                    if not token:
                        stocks[code]["issues"].insert(0, "缺少核验资料凭据")
                    continue
                except Exception as exc:  # 不记录响应内容或令牌。
                    reason = "取证异常 " + type(exc).__name__
            stocks[code] = dict(summarize(code, signal, buy, seen, {}, [], [], [reason]), **names[code])
    return stocks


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
    if same and (attempts >= MAX_TRIES or not any(v["issues"] for v in old["stocks"].values())
                 or stamp.timestamp() - old["checked"] < RETRY[stage]):
        if stamp.timestamp() - cache.get("retry", 0) >= 60:
            cache["retry"] = stamp.timestamp()
            if writer and cache.get("sent") != old["checked"]:
                writer(old["receipt"])
                cache["sent"] = old["checked"]
        if stage == "NIGHT" and writer and picks:
            prefetch(root, picks, batch, clock)
        return
    # 规则升级不能跳过新核验。旧凭据仍交给 receipt 逐项承接。
    prior = old if old.get("rules") == REVIEW_RULES else {}
    if gather is None:
        stocks = collect(root, picks, signal, buy, stage, prior, clock, batch)
    else:
        stocks = gather(root, picks, signal, buy, stage, prior, clock)
    end = clock()
    if window(end, dates) != period or read(root, base, signal, buy, end, cache) != (picks, missing):
        return  # 换批或数据源更正，下一轮按新输入核实。
    report = dict(format=FORMAT, rules=REVIEW_RULES, signal=signal, buy=buy, stage=stage, checked=end.timestamp(),
                  checked_at=end.isoformat(), attempt=attempts + 1, readonly=writer is None, stocks=stocks, missing=missing, picks=picks)
    if stage == "PREOPEN" and batch.warmed:
        report["overnight"] = dict(attempted=sorted(batch.warmed), added=batch.added, failures=batch.failures)
    report["receipt"] = receipt(report, old)
    save(folder / (stage + "_" + end.strftime("%Y%m%d%H%M%S%f") + ".json"), report)
    save(path, report)
    if writer:
        writer(report["receipt"])
        cache["sent"] = report["checked"]
    cache["retry"] = end.timestamp()


def tick(root, base, runner, dates, log, clock=now, thread=threading.Thread):
    """沿用原有轮询，无常驻线程。单轮网络和通知失败不会卡住转发主循环。"""
    previous = runner.get("risk_worker")
    if previous is not None and previous.is_alive():
        return
    period = window(clock(), dates)
    if not period:
        return

    def task():
        try:
            run(root, base, period, dates, runner.setdefault("risk_cache", {}), clock, writer=publish)
        except Exception as exc:
            log("候选风险核验或凭据写入异常 " + type(exc).__name__)

    worker = thread(target=task, name="candidate-review", daemon=True)
    runner["risk_worker"] = worker
    worker.start()
