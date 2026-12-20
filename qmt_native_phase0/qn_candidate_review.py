"""转发程序的候选风险核验、过滤凭据与提示。复用现有轮询，所有取证和通知均离开转发主线程。"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
import threading
import time

from qmt_native_phase0.qn_candidate_evidence import ReviewSource, inspect_candidate, summarize
from qmt_native_phase0.qn_c_risk_evidence import BJ, _token
from qmt_native_phase0.qn_state_sink import read_committed_snapshot
from qmt_native_phase0.qn_candidate_gate import publish, receipt
from src.c_risk import review_stage
from src.portfolio_ace_m import AC_LEGS, ALL_LEGS, M_LEG

M_FILE = "reports/strategy_m/m_signals_recent.json"
L_FILE = "reports/strategy_l/l_signals_recent.json"
FORMAT = 2
RETRY = {"CLOSE": 600, "NIGHT": 600, "PREOPEN": 90}
NAMES = {"CLOSE": "收盘", "NIGHT": "夜间", "PREOPEN": "盘前"}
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


def notices(report):
    """同一信号日按股票和有效事实去重。正常无变化不推送，原有风险和核验缺口分别保留。"""
    items = {}
    for code, data in report["stocks"].items():
        if not data.get("red") and not data["level"] and not data["issues"]:
            continue
        active = [e for e in data["events"] if e["active"]]
        ids = sorted({e["art"] for e in active})
        # 未取得的资料首次在盘前集中提示。已发现的风险随查随报。
        if data.get("red") or data["level"] or report["stage"] == "PREOPEN":
            items[code] = dict(legs=data["legs"], grade=data["grade"], reasons=data["reasons"],
                               pending=data["issues"], evidence=ids, red=data.get("red", []))
    if report["missing"] and report["stage"] == "PREOPEN":
        items["missing"] = report["missing"]
    return items


def deliver(folder, report, push):
    receipt = folder / "notified.json"
    previous = load(receipt).get("items", {})
    items = notices(report)
    label = "%s · %s" % (report["buy"][4:6] + "-" + report["buy"][6:], NAMES[report["stage"]])
    for key in sorted(set(items) | set(previous)):
        if previous.get(key) == items.get(key):
            continue
        if key == "missing":
            head = "候选资料待核" if key in items else "候选资料已补齐"
            body = "、".join(items.get(key, previous.get(key, []))) + " 候选来源" + (
                "未核实，不能判定为无候选。" if key in items else "已收到。")
        elif key not in items:
            if report["missing"] or any(r["issues"] for r in report["stocks"].values()):
                continue
            head = "候选复核更新"
            body = key + (" 已不在本轮候选中。" if key not in report["stocks"] else " 本轮未再检出先前提示的线索。")
            if key in report["stocks"]:
                updates = [e for e in report["stocks"][key]["events"]
                           if e.get("closed_by") and e["art"] in previous[key].get("evidence", [])]
                if updates:
                    item = updates[-1]
                    body = key + " " + item["kind"] + "已转历史记录，" + item.get("history_reason", "已匹配同案结案文书")
                    body += "\nhttps://pdf.dfcfw.com/pdf/H2_" + item["closed_by"] + "_1.pdf"
        else:
            value = items[key]
            data = report["stocks"][key]
            head = "候选风险 · " + ("红色排除" if value["red"] else
                                  "橙色预警" if data["level"] >= 2 else "黄色预警" if data["level"] else "资料待核")
            lines = ["、".join(data["legs"]) + " " + data["name"] + " " + key]
            lines += value["red"] + value["reasons"][:3] + value["pending"][:1]
            if len(value["reasons"]) > 3:
                lines.append("另有%d项线索，详见候选复核记录" % (len(value["reasons"]) - 3))
            sources = [e for e in data["events"] if e.get("red")] if value["red"] else data["events"]
            top = max(sources, key=lambda e: (e["active"], e["available_at"].replace("-", "")), default=None)
            if top and (top["active"] or top.get("red")):
                seen = top["available_at"].replace("T", " ")[:16]
                lines.extend(["公开 " + seen + " " + top["title"][:48], top["source"]])
            body = "\n".join(lines)
        receipt_data = report.get("receipt", {})
        tail = "仅作风险提醒，未改变交易计划。"
        if key in receipt_data.get("red", {}):
            tail = "新版规则排除该股本轮新开仓，已有持仓按原计划处理。"
        elif key in report["stocks"] and receipt_data and not receipt_data["covered"].get(key):
            tail = "尚无有效核验凭据，等待补核。"
        if not push(head + "｜" + label, body + "\n" + tail, True):
            return False
        if key in items:
            previous[key] = items[key]
        else:
            previous.pop(key, None)
        save(receipt, dict(format=FORMAT, items=previous))
    return True


def collect(root, names, signal, buy, stage, prior, clock):
    """同股只查一次。失败重试时先处理上轮未覆盖的标的，不重复抓取已完成的股票。"""
    import requests
    try:
        token = _token(root)
    except (OSError, UnicodeError):
        token = ""  # 凭据不可读仍检查公开公告，各项缺口单独留档。
    stocks, done = {}, {}
    until = time.monotonic() + LIMIT
    if prior.get("stage") == stage:
        done = {k: v for k, v in prior.get("stocks", {}).items() if not v["issues"]}
    with requests.Session() as session:
        session.trust_env = False
        source = ReviewSource(session, token)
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
                    stocks[code] = dict(inspect_candidate(source, code, signal, buy, seen), **names[code])
                    if not token:
                        stocks[code]["issues"].insert(0, "缺少核验资料凭据")
                    continue
                except Exception as exc:  # 不记录响应内容或令牌。
                    reason = "取证异常 " + type(exc).__name__
            stocks[code] = dict(summarize(code, signal, buy, seen, {}, [], [], [reason]), **names[code])
    return stocks


def run(root, base, period, dates, cache, push, clock=now, read=roster, gather=collect, writer=None):
    signal, buy, stage = period
    folder = root / "reports/candidate_risk" / signal
    path = folder / "latest.json"
    old = load(path)
    stamp = clock()
    picks, missing = read(root, base, signal, buy, stamp, cache)
    if old.get("buy") != buy or old.get("signal") != signal or (writer and old.get("readonly")):
        old = {}
    same = old.get("stage") == stage and old.get("picks") == picks and old.get("missing") == missing
    attempts = old.get("attempt", 1) if same else 0
    if same and (attempts >= MAX_TRIES or not any(v["issues"] for v in old["stocks"].values())
                 or stamp.timestamp() - old["checked"] < RETRY[stage]):
        if stamp.timestamp() - cache.get("retry", 0) >= 60:
            cache["retry"] = stamp.timestamp()
            if writer and cache.get("sent") != old["checked"]:
                writer(old["receipt"])
                cache["sent"] = old["checked"]
            deliver(folder, old, push)
        return
    stocks = gather(root, picks, signal, buy, stage, old, clock)
    end = clock()
    if window(end, dates) != period or read(root, base, signal, buy, end, cache) != (picks, missing):
        return  # 换批或数据源更正，下一轮按新输入核实。
    report = dict(format=FORMAT, signal=signal, buy=buy, stage=stage, checked=end.timestamp(),
                  checked_at=end.isoformat(), attempt=attempts + 1, readonly=writer is None, stocks=stocks, missing=missing, picks=picks)
    report["receipt"] = receipt(report, old)
    save(folder / (stage + "_" + end.strftime("%Y%m%d%H%M%S%f") + ".json"), report)
    save(path, report)
    if writer:
        writer(report["receipt"])
        cache["sent"] = report["checked"]
    cache["retry"] = end.timestamp()
    deliver(folder, report, push)


def tick(root, base, runner, dates, push, log, clock=now, thread=threading.Thread):
    """沿用原有轮询，无常驻线程。单轮网络和通知失败不会卡住转发主循环。"""
    previous = runner.get("risk_worker")
    if previous is not None and previous.is_alive():
        return
    period = window(clock(), dates)
    if not period:
        return

    def task():
        try:
            run(root, base, period, dates, runner.setdefault("risk_cache", {}), push, clock, writer=publish)
        except Exception as exc:
            log("候选风险核验或凭据写入异常 " + type(exc).__name__)

    worker = thread(target=task, name="candidate-review", daemon=True)
    runner["risk_worker"] = worker
    worker.start()
