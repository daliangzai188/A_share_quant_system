"""只读提取已提交的 QMT 证据。不得导入交易网关、执行 SQL 或把原始请求写入报告。"""

from __future__ import annotations

import base64
import csv
import datetime as dt
import hashlib
import io
import json
import math
import os
import re
import zlib
from collections import defaultdict
from pathlib import Path

from qmt_native_phase0.qn_state_sink import STATE_LINE, read_committed_snapshot

BJ = dt.timezone(dt.timedelta(hours=8))
DB = "data/state/execution_events.sqlite3"
TRACK = "reports/execution_tracking/"
SUMMARY = TRACK + "trade_completion_summary.csv"
ACCOUNT = TRACK + "account_daily.csv"
PLANS = TRACK + "trade_execution_plan.csv"
POSITIONS = "data/processed/positions.json"
FILES = (DB, SUMMARY, ACCOUNT, PLANS, POSITIONS)
TERMINAL = {"FILLED", "REJECTED", "CANCELLED"}
CASH = re.compile(r"(\d{4}-\d\d-\d\d) (09:[12]\d:\d\d) .*实盘定仓：.*可用资金([0-9.]+)元，总资产([0-9.]+)元")


def number(value):
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise ValueError("数值缺失或非法")
    return result


def shares(value):
    n = number(value)
    if not n.is_integer():
        raise ValueError("成交数量非整数")
    return int(n)


def rows(data):
    return list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))


def disk_snapshot(base, day):
    saved, files = read_committed_snapshot(str(base / "state" / "live"), FILES)
    if saved[:10].replace("-", "") != day or saved[11:16] < "15:05":
        raise ValueError("缺少当日盘后已提交快照")
    return saved, files


def observations(folder: Path, day: str, *, bodies=False, cache=None):
    """逐行流式读取。在线仅看盘前资金和已提交版本，离线才保留需要的文件内容。"""
    parts, manifests, data = {}, {}, {}
    history, cash = defaultdict(list), {}
    latest = None
    saved, updated = {}, {}
    if cache and not bodies and cache.is_file():
        try:
            payload = json.loads(cache.read_text(encoding="utf-8"))
            if (
                isinstance(payload, dict)
                and payload.get("format") == 1
                and isinstance(payload.get("files"), dict)
            ):
                saved = payload["files"]
        except (ValueError, OSError) as exc:
            print("EXECUTION_REVIEW_CACHE_REBUILD", type(exc).__name__)
    for path in sorted(folder.glob("XtClient_FormulaOutput_????????.log")):
        date = path.stem[-8:]
        if date > day or not date.isdigit():
            continue
        # 历史元数据仅在外部例行检查复用。盘后正文和当天版本始终从源文件重读。
        stat = path.stat()
        signature = [stat.st_size, stat.st_mtime_ns]
        old = saved.get(date)
        if date < day and isinstance(old, dict) and old.get("signature") == signature:
            meta = old.get("data")
            if isinstance(meta, str) and hashlib.sha256(meta.encode()).hexdigest() == old.get("digest"):
                parsed = json.loads(meta)
                history[date] = [tuple(v) for v in parsed["history"]]
                if parsed["cash"]:
                    cash[date] = tuple(parsed["cash"])
                updated[date] = old
                continue
        with path.open("rb") as stream:
            for line in stream:
                if "实盘定仓".encode() in line:
                    row = CASH.search(line.decode("utf-8", "replace"))
                    if row and row[1].replace("-", "") == date and row[2] < "09:25:00":
                        cash.setdefault(date, (row[2], number(row[3]), number(row[4])))
                if b"[A_SYSTEM_STATE live]" not in line or (not bodies and b"live] B " in line):
                    continue
                rec = STATE_LINE.search(line)
                if not rec or rec[1] != b"live":
                    continue
                if rec[7]:
                    meta = manifests.pop(rec[7], None)
                    if not meta:
                        continue
                    stamp = meta["saved_at"]
                    when = stamp[:10].replace("-", "")
                    if when != date:
                        continue
                    version = meta.get("release") or "未知"
                    if not history[when] or history[when][-1][1] != version:
                        history[when].append((stamp[11:19], version))
                    if bodies and when == day and stamp[11:16] >= "15:05":
                        if latest is None or stamp >= latest["saved_at"]:
                            latest = meta
                    continue
                kind, key, i, n, value = rec.groups()[1:6]
                slots = parts.setdefault(key, {})
                slots[int(i)] = value
                if len(slots) != int(n):
                    continue
                packed = b"".join(slots[j] for j in range(1, int(n) + 1))
                del parts[key]
                if kind == b"B":
                    data[key.decode()] = packed
                else:
                    if hashlib.sha256(packed).hexdigest()[:32] != key.decode():
                        raise ValueError("快照清单校验失败")
                    manifests[key] = json.loads(zlib.decompress(base64.b64decode(packed, validate=True)))
        history[date].sort(key=lambda x: x[0])
        if cache and not bodies:
            payload = json.dumps(dict(history=history[date], cash=cash.get(date)))
            updated[date] = dict(
                signature=signature, data=payload, digest=hashlib.sha256(payload.encode()).hexdigest()
            )
    if cache and not bodies and saved != updated:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_suffix(".tmp")
            tmp.write_text(json.dumps(dict(format=1, files=updated)), encoding="utf-8")
            os.replace(tmp, cache)
        except OSError as exc:
            print("EXECUTION_REVIEW_CACHE_WRITE", type(exc).__name__)
    files = {}
    if bodies:
        if not latest:
            raise ValueError("未找到截止日盘后提交记录")
        for name in FILES:
            item = latest["files"].get(name)
            if item and item[0]:
                bid, _, size, _ = item
                if bid not in data:
                    raise ValueError("历史快照缺少文件 " + name)
                content = zlib.decompress(base64.b64decode(data[bid], validate=True))
                if len(content) != size or hashlib.sha256(content).hexdigest()[:32] != bid:
                    raise ValueError("历史快照文件校验失败 " + name)
                files[name] = content
    return history, cash, files


def parse_intents(payload, day, history):
    """只解析导出的 trade_intents，按唯一意图计数；多次状态回写、成交分片不相加。"""
    text = payload.decode("utf-8")
    schema = re.search(r"CREATE TABLE trade_intents \((.*?)\);", text, re.S)
    if not schema:
        raise ValueError("快照没有交易意图结构")
    columns = re.findall(r"^\s*([a-z_]\w*)\s+(?:TEXT|INTEGER|REAL)\b", schema[1], re.M)
    seen, accounts, result = set(), set(), []
    for line in text.splitlines():
        if not line.startswith('INSERT INTO "trade_intents"'):
            continue
        if not line.endswith(");") or "VALUES(" not in line:
            raise ValueError("交易意图格式不完整")
        fields = next(csv.reader([line.split("VALUES(", 1)[1][:-2]], quotechar="'", strict=True))
        row = dict(zip(columns, fields, strict=True))
        date = row["business_date"]
        if date > day:
            continue
        if row["intent_id"] in seen:
            raise ValueError("重复交易意图")
        seen.add(row["intent_id"])
        accounts.add(row["account_fingerprint"])
        if len(accounts) > 1:
            raise ValueError("不同账户不能合计")
        stamp = dt.datetime.fromisoformat(row["created_at"])
        if not stamp.tzinfo or stamp.astimezone(BJ).strftime("%Y%m%d") != date:
            raise ValueError("意图日期不一致")
        tm = stamp.astimezone(BJ).strftime("%H:%M:%S")
        releases = [rel for t, rel in history.get(date, []) if t <= tm]
        release = releases[-1] if releases else "未知"
        qty, filled = shares(row["target_qty"]), shares(row["filled_qty"])
        value = number(row["filled_amount"])
        if (
            filled > qty
            or bool(filled) != bool(value)
            or row["side"] not in ("BUY", "SELL")
            or row["status"] == "FILLED"
            and filled != qty
        ):
            raise ValueError("意图数量或金额不自洽")
        error = row["error_code"]
        # 只保留分类，不落盘账号、意图 ID、原始异常或请求参数。
        if re.search(r"(?<![0-9])88009(?![0-9])", row["error_message"]) or error == "88009":
            error = "88009"
        elif "Outside permitted order" in row["error_message"]:
            error = "OUTSIDE_SESSION"
        elif "BROKER_REJECTED" in row["error_message"]:
            error = "BROKER_REJECTED"
        elif error not in ("SUBMIT_NOT_DELIVERED", "TimeoutError", "QMT_REJECTED", ""):
            error = "OTHER"
        result.append(
            dict(
                day=date,
                time=tm,
                leg=row["strategy_leg"],
                code=row["ts_code"],
                side=row["side"],
                status=row["status"],
                reason=error,
                version=release,
                price=number(row["limit_price"]),
                requested=qty,
                qty=filled,
                amount=round(value, 4),
            )
        )
    return sorted(result, key=lambda item: (item["day"], item["time"]))


def auction_review(intents, evidence, buffer):
    """重建申报瞬间的限价冻结需求。撤单/拒单的终态不能反推之前的可用额。"""
    groups = defaultdict(list)
    for i in intents:
        if i["side"] == "BUY" and "09:15:00" <= i["time"] < "09:25:00":
            groups[i["day"]].append(i)
    checks = []
    for date, items in sorted(groups.items()):
        items.sort(key=lambda row: row["time"])
        when, available, asset = evidence.get(date, ("", None, None))
        if when > items[0]["time"]:
            available = asset = None
        total = round(sum(row["price"] * row["requested"] for row in items), 2)
        unknown = any(row["price"] <= 0 for row in items)
        # 历史“实盘定仓”只打印整数元；边界内不得断言资金不足。
        gap = None if available is None or unknown else round(available - total, 2)
        if gap is None:
            state = "证据不足"
        elif gap < -0.5:
            state = "申报总额超过可用"
        elif gap < buffer + 0.5:
            state = "缓冲或取整边界"
        else:
            state = "覆盖申报额及缓冲"
        checks.append(
            dict(
                day=date,
                available=available,
                asset=asset,
                requested=total if not unknown else None,
                balance=gap,
                buffer=buffer,
                result=state,
                legs=[i["leg"] for i in items],
                rejected=[i["code"] for i in items if i["status"] == "REJECTED"],
            )
        )
    return checks
