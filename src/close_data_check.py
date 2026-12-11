"""收盘数据核对（2026-12-10 起，用户要求：既不能漏掉，也不能算错；要能自己发现、自己改正，不靠人每天重跑）。

起因：QMT原生版15:10用QMT行情快照补当天日线、再从日线挑涨停股。12-07~12-09行情线路落后，快照停在一两个小时前，
涨停池分别少了2/8/21只；12-09全市场连板数算成8（实际15），A把同星科技漏掉了。过去日子的涨停池QMT一直留着、
不会重算，少的股票也一直少着。

本模块是三道防线的共同部分（纯Python，QMT内置的Python 3.6也能跑）：
1. 参考数据：QMT外的推送转发程序（scripts/build_close_reference.py）收盘后从Tushare——回测用的同一个数据源——取
   信号日的全市场日线和最近 reference_days 个交易日的涨停池，前后两次取到的一样才写进注册表；QMT宿主读进
   data/reference/close_reference.json。
2. 核对（compare_* / check_against_reference）：QMT自己采的数据和参考数据逐只比。标准按2026-10-23~12-09共34个交易日
   2646只涨停股、17天全市场日线的实测定：
   - 涨停池：股票名单必须完全相同；收盘价、连板天数必须相同；封单金额相差不超过 fd_amount_tolerance（实测最大1.1%）。
     首次/最后封板时间、炸板次数是QMT逐笔还原和Tushare口径不同（平时约12%的股票炸板次数差1~2次），不拿来判错。
   - 日线（信号日）：Tushare有成交的股票QMT都要有；开、高、低、收、昨收必须相同；成交量、成交额相差不超过
     volume_tolerance（北交所不比量额：QMT含大宗/盘后成交，平时就比Tushare多）。
3. 门禁（close_data_gate）：配置 close_data_check.enabled 打开时，信号日的数据要核对通过（一致，或自动重算/改用
   Tushare后一致）第二天ACE（A/C/E/D）和M才开新仓；到 repair_cutoff 还没核对通过就不开，并推送原因（用户2026-12-09
   选择：重算后仍不一致改用Tushare数据；Tushare也取不到，ACE当天不开新仓并推送）。L用自己的龙虎榜数据，不受影响。

核对和自动重算由守护进程 src/daemon/close_check.py 做；QMT采集（QMT工作仓库的 collect_all_data 替换版）读同一份参考
数据：过去日子的涨停池对不上就重算，重算后仍对不上就整天改用参考数据；信号日日线缺的、对不上的股票用参考数据补。
"""
from __future__ import annotations

import base64
import csv
import datetime as _dt
import hashlib
import io
import json
import math
import zlib
from pathlib import Path
from typing import Any

from src.market_rules import market_segment

REFERENCE_PATH = Path("data") / "reference" / "close_reference.json"
STATUS_PATH = Path("data") / "state" / "close_data_check.json"
PLAN_GENERATION_DIR = Path("data") / "state"
REPAIR_NOTE_PATH = Path("data") / "state" / "close_data_repair.json"
STALE_NOTE_PATH = Path("data") / "state" / "close_snapshot_stale.json"
FEED_VERSION = "v1"
REGISTRY_VALUE = "CloseRef"

LIMIT_COLUMNS = ["trade_date", "ts_code", "name", "close", "pct_chg", "fd_amount", "first_time", "last_time",
                 "open_times", "limit", "limit_amount", "limit_times", "limit_data_source", "limit_data_quality",
                 "strategy_compatible"]
DAILY_COLUMNS = ["ts_code", "open", "high", "low", "close", "pre_close", "vol", "amount"]
PRICE_FIELDS = ("open", "high", "low", "close", "pre_close")
PRICE_TOLERANCE = 0.005          # 价格都是两位小数，差一分钱以上才算不同
VERIFIED = ("confirmed", "corrected")
STATUS_KEEP_DAYS = 15
SAMPLE_NAMES = 5
REASON_PREFIX = "收盘数据核对未通过"    # 播报按这个前缀区分“收盘数据”和“方案甲判定”两种不开仓原因

DEFAULTS = {
    "enabled": False,
    "reference_days": 10,
    "repair_cutoff": "08:30",
    "max_repairs": 2,
    "fd_amount_tolerance": 0.02,
    "volume_tolerance": 0.01,
    "snapshot_min_time": "15:00:00",
    "snapshot_stale_tolerance": 20,
}

STATUS_TEXT = {
    "pending": "等Tushare参考数据（一般收盘后一两个小时出来）",
    "repairing": "收盘数据或计划未就绪，正在自动重算",
    "plan_pending": "收盘计划和已核对的数据尚未对应",
    "confirmed": "已与Tushare逐只核对一致",
    "corrected": "已自动重算，数据与Tushare核对一致",
    "failed": "收盘数据或计划未核对通过",
    "unavailable": "到截止时间还没取到Tushare参考数据",
    "missing": "没有核对记录",
}


def settings_from_config(config: dict[str, Any] | None) -> dict[str, Any]:
    section = (config or {}).get("close_data_check") or {}
    out = dict(DEFAULTS)
    for key in DEFAULTS:
        if key in section and section[key] is not None:
            out[key] = section[key]
    out["enabled"] = bool(out["enabled"])
    return out


# ── 注册表里的参考数据：v1|信号日|sha256前16位|base64(zlib(JSON)) ─────────────────────────


def encode_feed(payload: dict[str, Any]) -> str:
    signal_date = str(payload.get("signal_date", ""))
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    body = base64.b64encode(zlib.compress(text.encode("utf-8"), 9)).decode("ascii")
    digest = hashlib.sha256(body.encode("ascii")).hexdigest()[:16]
    return "|".join((FEED_VERSION, signal_date, digest, body))


def decode_feed(text: str) -> tuple[dict[str, Any] | None, str]:
    """(参考数据, '') 或 (None, 原因)。格式、校验码、日期任一不对都不用。"""
    parts = str(text or "").strip().split("|")
    if len(parts) != 4 or parts[0] != FEED_VERSION:
        return None, "格式不认识"
    signal_date, digest, body = parts[1], parts[2], parts[3]
    if hashlib.sha256(body.encode("ascii", "replace")).hexdigest()[:16] != digest:
        return None, "校验码不对"
    try:
        payload = json.loads(zlib.decompress(base64.b64decode(body)).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - 解不开就按坏数据处理
        return None, "解不开：%s" % type(exc).__name__
    problem = reference_problem(payload)
    if problem:
        return None, problem
    if str(payload.get("signal_date")) != signal_date:
        return None, "信号日和标记不一致"
    return payload, ""


def reference_problem(payload: Any) -> str:
    """参考数据结构检查；空串=可以用。"""
    if not isinstance(payload, dict):
        return "不是JSON对象"
    signal_date = str(payload.get("signal_date", ""))
    if len(signal_date) != 8 or not signal_date.isdigit():
        return "信号日不对"
    daily = payload.get("daily") or {}
    limits = payload.get("limit_lists") or {}
    if signal_date not in daily or signal_date not in limits:
        return "缺信号日的日线或涨停池"
    for day, table in list(daily.items()) + list(limits.items()):
        if not isinstance(table, dict) or not isinstance(table.get("rows"), list):
            return "%s 的表格式不对" % day
    if daily[signal_date].get("columns") != DAILY_COLUMNS:
        return "日线列不对"
    if any(t.get("columns") != LIMIT_COLUMNS for t in limits.values()):
        return "涨停池列不对"
    if len(daily[signal_date]["rows"]) < 4000:
        return "信号日日线只有%d行" % len(daily[signal_date]["rows"])
    if not limits[signal_date]["rows"]:
        return "信号日涨停池是空的"
    return ""


def build_reference(signal_date: str, daily_rows: list[dict[str, Any]], limit_lists: dict[str, list[dict[str, Any]]],
                    *, generated_at: str, source: str = "tushare") -> dict[str, Any]:
    """推送转发程序用：把Tushare取来的行整理成参考数据（涨停池按Tushare采集器写raw文件的同一格式）。"""

    def cell(value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, float):
            return None if value != value else value
        if hasattr(value, "item"):
            return cell(value.item())
        return value

    def limit_row(row: dict[str, Any], day: str) -> list[Any]:
        out = []
        for col in LIMIT_COLUMNS:
            if col == "trade_date":
                out.append(day)
            elif col == "limit_data_source":
                out.append("limit_list_d")
            elif col == "limit_data_quality":
                out.append("full")
            elif col == "strategy_compatible":
                out.append(True)
            elif col in ("first_time", "last_time"):
                value = cell(row.get(col))
                out.append(None if value is None else str(value))
            else:
                out.append(cell(row.get(col)))
        return out

    daily = sorted(([str(r["ts_code"])] + [cell(r.get(c)) for c in DAILY_COLUMNS[1:]] for r in daily_rows),
                   key=lambda r: r[0])
    limits = {}
    for day, rows in limit_lists.items():
        limits[str(day)] = {"columns": list(LIMIT_COLUMNS),
                            "rows": sorted((limit_row(r, str(day)) for r in rows), key=lambda r: r[1])}
    return {"version": 1, "source": source, "signal_date": str(signal_date), "generated_at": generated_at,
            "daily": {str(signal_date): {"columns": list(DAILY_COLUMNS), "rows": daily}},
            "limit_lists": limits}


def reference_digest(payload: dict[str, Any]) -> str:
    """参考数据内容的摘要（不含生成时间）：前后两次取到的一样才算稳定。"""
    body = {k: v for k, v in payload.items() if k != "generated_at"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


# ── 读写 ─────────────────────────────────────────────────────────────────────


def load_reference(project_root: Path) -> dict[str, Any] | None:
    path = Path(project_root) / REFERENCE_PATH
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return None if reference_problem(payload) else payload


def reference_limit_rows(reference: dict[str, Any], day: str) -> list[dict[str, Any]] | None:
    table = (reference.get("limit_lists") or {}).get(str(day))
    if not table:
        return None
    return [dict(zip(table["columns"], row)) for row in table["rows"]]


def reference_daily_rows(reference: dict[str, Any], day: str) -> list[dict[str, Any]] | None:
    table = (reference.get("daily") or {}).get(str(day))
    if not table:
        return None
    return [dict(zip(table["columns"], row)) for row in table["rows"]]


def read_csv_rows(path: Path) -> list[dict[str, str]] | None:
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except OSError:
        return None
    return list(csv.DictReader(io.StringIO(text)))


def _num(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _int(value: Any) -> int | None:
    number = _num(value)
    return None if number is None else int(round(number))


# ── 核对 ─────────────────────────────────────────────────────────────────────


def compare_limit_rows(qmt_rows: list[dict[str, Any]] | None, ref_rows: list[dict[str, Any]],
                       *, fd_tolerance: float) -> dict[str, Any]:
    """涨停池：名单、收盘价、连板天数、封单金额。qmt_rows=None 表示QMT这一天没有涨停池文件。"""
    ref = {str(r["ts_code"]): r for r in ref_rows}
    qmt = {str(r["ts_code"]): r for r in (qmt_rows or [])}
    missing = sorted(set(ref) - set(qmt))
    extra = sorted(set(qmt) - set(ref))
    diffs = []
    for code in sorted(set(ref) & set(qmt)):
        q, r = qmt[code], ref[code]
        qc, rc = _num(q.get("close")), _num(r.get("close"))
        if qc is None or rc is None or abs(qc - rc) > PRICE_TOLERANCE:
            diffs.append([code, "close", q.get("close"), r.get("close")])
        if _int(q.get("limit_times")) != _int(r.get("limit_times")):
            diffs.append([code, "limit_times", q.get("limit_times"), r.get("limit_times")])
        qf, rf = _num(q.get("fd_amount")), _num(r.get("fd_amount"))
        if (qf is None or rf is None or qf < 0 or rf < 0
                or (qf != rf and (not qf or not rf or abs(qf / rf - 1.0) > fd_tolerance))):
            diffs.append([code, "fd_amount", q.get("fd_amount"), r.get("fd_amount")])
    names = {code: str(ref[code].get("name") or "") for code in missing}
    names.update({code: str(qmt[code].get("name") or "") for code in extra})
    return {"file_missing": qmt_rows is None, "qmt_count": len(qmt), "ref_count": len(ref), "missing": missing,
            "extra": extra, "diffs": diffs, "names": names,
            "ok": qmt_rows is not None and not missing and not extra and not diffs}


def compare_daily_rows(qmt_rows: list[dict[str, Any]] | None, ref_rows: list[dict[str, Any]],
                       *, volume_tolerance: float) -> dict[str, Any]:
    """日线：Tushare有成交的股票QMT都要有，价格相同，量额（北交所除外）在容差内。QMT多出来的只计数。"""
    ref = {str(r["ts_code"]): r for r in ref_rows if (_num(r.get("vol")) or 0) > 0}
    qmt = {str(r["ts_code"]): r for r in (qmt_rows or [])}
    missing = sorted(set(ref) - set(qmt))
    price_diffs, volume_diffs = [], []
    for code in sorted(set(ref) & set(qmt)):
        q, r = qmt[code], ref[code]
        for field in PRICE_FIELDS:
            qv, rv = _num(q.get(field)), _num(r.get(field))
            if qv is None or rv is None or abs(qv - rv) > PRICE_TOLERANCE:
                price_diffs.append([code, field, q.get(field), r.get(field)])
                break
        if market_segment(code) == "bj":
            continue
        for field in ("vol", "amount"):
            qv, rv = _num(q.get(field)), _num(r.get(field))
            if qv is None or rv is None or (rv > 0 and abs(qv / rv - 1.0) > volume_tolerance):
                volume_diffs.append([code, field, q.get(field), r.get(field)])
                break
    return {"file_missing": qmt_rows is None, "qmt_count": len(qmt), "ref_count": len(ref), "missing": missing,
            "extra_count": len(set(qmt) - set(ref)), "price_diffs": price_diffs, "volume_diffs": volume_diffs,
            "ok": qmt_rows is not None and not missing and not price_diffs and not volume_diffs}


def check_against_reference(project_root: Path, reference: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
    """QMT现有的raw文件和参考数据逐日逐只比；返回 {ok, days, summary}。"""
    raw = Path(project_root) / "data" / "raw"
    days: dict[str, dict[str, Any]] = {}
    for day in sorted((reference.get("limit_lists") or {}), reverse=True):
        rows = read_csv_rows(raw / "limit_list" / ("%s.csv" % day))
        days.setdefault(day, {})["limit"] = compare_limit_rows(
            rows, reference_limit_rows(reference, day) or [], fd_tolerance=float(settings["fd_amount_tolerance"]))
    for day in sorted(reference.get("daily") or {}):
        rows = read_csv_rows(raw / "daily" / ("%s.csv" % day))
        days.setdefault(day, {})["daily"] = compare_daily_rows(
            rows, reference_daily_rows(reference, day) or [], volume_tolerance=float(settings["volume_tolerance"]))
    ok = all(part["ok"] for item in days.values() for part in item.values())
    return {"ok": ok, "signal_date": str(reference.get("signal_date")), "days": days,
            "summary": "" if ok else describe_mismatch(days)}


def _mmdd(day: str) -> str:
    return "%s-%s" % (day[4:6], day[6:8]) if len(day) == 8 else day


def _sample(codes: list[str], names: dict[str, str]) -> str:
    shown = ["%s(%s)" % (names.get(c) or c, c) if names.get(c) else c for c in codes[:SAMPLE_NAMES]]
    return "、".join(shown) + ("等" if len(codes) > SAMPLE_NAMES else "")


def describe_mismatch(days: dict[str, dict[str, Any]]) -> str:
    """给推送看的一句话：哪天、少了/多了哪些涨停股、哪些字段不同、日线差多少只。"""
    field_names = {"close": "收盘价", "limit_times": "连板天数", "fd_amount": "封单金额"}
    parts = []
    for day in sorted(days, reverse=True):
        item, bits = days[day], []
        limit = item.get("limit")
        if limit and not limit["ok"]:
            if limit["file_missing"]:
                bits.append("QMT没有涨停池（Tushare %d只）" % limit["ref_count"])
            else:
                if limit["missing"]:
                    bits.append("涨停池少%d只：%s" % (len(limit["missing"]), _sample(limit["missing"], limit["names"])))
                if limit["extra"]:
                    bits.append("涨停池多%d只：%s" % (len(limit["extra"]), _sample(limit["extra"], limit["names"])))
                fields = {}
                for code, field, _q, _r in limit["diffs"]:
                    fields.setdefault(field, []).append(code)
                for field, codes in sorted(fields.items()):
                    bits.append("%s不同%d只：%s" % (field_names.get(field, field), len(codes), _sample(codes, {})))
        daily = item.get("daily")
        if daily and not daily["ok"]:
            if daily["file_missing"]:
                bits.append("QMT没有日线")
            else:
                if daily["missing"]:
                    bits.append("日线缺%d只" % len(daily["missing"]))
                if daily["price_diffs"]:
                    bits.append("日线价格不同%d只" % len(daily["price_diffs"]))
                if daily["volume_diffs"]:
                    bits.append("日线成交量/额不同%d只" % len(daily["volume_diffs"]))
        if bits:
            parts.append("%s：%s" % (_mmdd(day), "，".join(bits)))
    return "；".join(parts)


# ── 核对结果（守护进程写，开仓门禁读；data/state 下，QMT重启后还在） ───────────────────────


def _status_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_json_atomically(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def _plan_generation_path(project_root: Path, signal_date: str) -> Path:
    return Path(project_root) / PLAN_GENERATION_DIR / ("close_plan_generation_%s.json" % signal_date)


def invalidate_close_plan_generation(project_root: Path, signal_date: str) -> None:
    """重跑前撤掉本日旧回执，避免部分步骤已换新而旧的开仓放行还有效。"""
    try:
        _plan_generation_path(project_root, signal_date).unlink()
    except FileNotFoundError:
        pass  # 可以忽略：旧计划核验记录已不存在。


def _digest_json(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def close_plan_input_signature(project_root: Path, signal_date: str, settings: dict[str, Any]) -> str | None:
    """采集结束、选股开始前的原始输入指纹。只完整读取会和Tushare逐只比对的文件。"""
    raw = Path(project_root) / "data" / "raw"
    calendar = read_csv_rows(raw / "trade_calendar.csv")
    if calendar is None:
        return None
    days = sorted({str(row["cal_date"]) for row in calendar
                   if str(row.get("exchange", "SSE")) in ("SSE", "")
                   and str(row.get("is_open")) in ("1", "1.0", "True")
                   and str(row.get("cal_date", "")) <= signal_date})
    if not days or days[-1] != signal_date:
        return None
    depth = max(20, int(settings["reference_days"]))
    checked = set(days[-int(settings["reference_days"]):])
    inventory = []
    for day in days[-depth:]:
        for folder in ("daily", "daily_basic", "limit_list"):
            path = raw / folder / ("%s.csv" % day)
            key = "%s/%s" % (folder, path.name)
            compared = (folder == "daily" and day == signal_date) or (folder == "limit_list" and day in checked)
            try:
                if compared:
                    inventory.append((key, hashlib.sha256(path.read_bytes()).hexdigest()))
                else:
                    stat = path.stat()
                    inventory.append((key, stat.st_size, stat.st_mtime_ns))
            except OSError:
                if day == signal_date or compared:
                    return None
                inventory.append((key, "missing"))
    stock_names = raw / "stock_names" / ("%s.csv" % signal_date)
    try:
        inventory.append(("names", hashlib.sha256(stock_names.read_bytes()).hexdigest()))
    except OSError:
        inventory.append(("names", "missing"))
    return _digest_json(inventory)


def _plan_artifact_signature(project_root: Path, signal_date: str, action_date: str) -> str | None:
    from src.rolling_signal_store import (
        NORMAL_SIGNAL_RUN_STATUSES,
        SIGNAL_READY,
        latest_signal_for_buy_date,
        signal_run_by_signal_date,
    )

    reports = Path(project_root) / "reports"
    ac_dir = reports / "paper_trade" / "ab_filtered_daily_ops"
    ac_path = ac_dir / ("a_strict_plus_c_hold3_%s_planned_orders.csv" % signal_date)
    try:
        # 验证实盘读取的最新文件就是本批流水线正式产物。
        latest = max(ac_dir.glob("*_planned_orders.csv"), key=lambda path: path.stat().st_mtime, default=None)
        if latest != ac_path:
            return None
        ac_content = ac_path.read_bytes()
    except OSError:
        return None
    if not ac_content:
        return None
    parts = [(ac_path.name, hashlib.sha256(ac_content).hexdigest())]
    for leg in ("e", "m"):
        directory = reports / ("strategy_%s" % leg)
        run = signal_run_by_signal_date(directory / ("%s_signal_runs_recent.json" % leg), signal_date)
        if not run or run.get("status") not in NORMAL_SIGNAL_RUN_STATUSES:
            return None
        picked = latest_signal_for_buy_date(directory / ("%s_signals_recent.json" % leg), action_date)
        if run.get("status") == SIGNAL_READY:
            if not picked or str(picked.get("signal_date", "")) != signal_date:
                return None
            if leg == "e" and (not run.get("ts_code") or picked.get("ts_code") != run["ts_code"]):
                return None
            if leg == "m" and (picked.get("status") != SIGNAL_READY or not picked.get("candidates")):
                return None
        elif picked and (leg == "e" or picked.get("candidates") or str(picked.get("signal_date", "")) != signal_date):
            return None
        parts.append((leg, run, picked))
    return _digest_json(parts)


def mark_close_plan_generation(project_root: Path, signal_date: str, action_date: str,
                               settings: dict[str, Any], collected_input: str | None) -> bool:
    """只由已成功生成A/C、E、M并写出停手判定的收盘流水线调用。"""
    plans = _plan_artifact_signature(project_root, signal_date, action_date)
    if not plans or not collected_input or collected_input != close_plan_input_signature(project_root, signal_date, settings):
        return False
    record = {"action_date": action_date, "source": collected_input, "plans": plans}
    path = _plan_generation_path(project_root, signal_date)
    _write_json_atomically(path, record)
    for old in sorted(path.parent.glob("close_plan_generation_*.json"))[:-STATUS_KEEP_DAYS]:
        try:
            old.unlink()
        except FileNotFoundError:
            pass  # 可以忽略：这一份过期记录已被清理。
    return True


def verified_plan_generation(project_root: Path, signal_date: str, action_date: str,
                             settings: dict[str, Any]) -> str | None:
    """交易闸和核对线程都检查本地原始输入与这趟成功生成的计划是否仍匹配。"""
    record = _status_json(_plan_generation_path(project_root, signal_date))
    if str(record.get("action_date", "")) != action_date or not record.get("source") or not record.get("plans"):
        return None
    if record["source"] != close_plan_input_signature(project_root, signal_date, settings):
        return None
    if record["plans"] != _plan_artifact_signature(project_root, signal_date, action_date):
        return None
    return _digest_json(record)


def load_stale_snapshot_note(project_root: Path, signal_date: str) -> dict[str, Any] | None:
    """返回指定信号日的行情快照落后记录，防止把前一交易日的通知挂到新计划。"""
    try:
        note = json.loads((project_root / STALE_NOTE_PATH).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return note if isinstance(note, dict) and str(note.get("trade_date", "")) == signal_date else None


def read_status(project_root: Path) -> dict[str, dict[str, Any]]:
    days = _status_json(Path(project_root) / STATUS_PATH).get("days")
    return days if isinstance(days, dict) else {}


def write_status(project_root: Path, signal_date: str, entry: dict[str, Any]) -> None:
    days = read_status(project_root)
    days[str(signal_date)] = dict(entry)
    keep = sorted(days)[-STATUS_KEEP_DAYS:]
    path = Path(project_root) / STATUS_PATH
    _write_json_atomically(path, {"days": {d: days[d] for d in keep}})


def status_for_action_date(project_root: Path, action_date: str) -> dict[str, Any] | None:
    matches = [e for e in read_status(project_root).values() if str(e.get("action_date")) == str(action_date)]
    return max(matches, key=lambda e: str(e.get("signal_date", ""))) if matches else None


def _cutoff_passed(settings: dict[str, Any], action_date: str, now: _dt.datetime) -> bool:
    today = now.strftime("%Y%m%d")
    if today != str(action_date):
        return today > str(action_date)
    return now.strftime("%H:%M") >= str(settings["repair_cutoff"])


def close_data_gate(config: dict[str, Any] | None, project_root: Path, action_date: str,
                    now: _dt.datetime | None = None) -> dict[str, Any]:
    """开仓门禁。返回 {enabled, allowed, decided, status, reason, note}。

    allowed：执行用，只有核对通过（confirmed/corrected）才是True。
    decided：结论已定（通过，或已判不通过、或已过截止时间仍未通过）；播报只在结论已定时把“不开新仓”写出来，
             收盘后到晚上等Tushare的这段时间显示“待核对”。
    """
    settings = settings_from_config(config)
    if not settings["enabled"]:
        return {"enabled": False, "allowed": True, "decided": True, "status": "disabled", "reason": "", "note": ""}
    if now is None:
        from src.utils.time_utils import now_beijing

        now = now_beijing()
    entry = status_for_action_date(project_root, action_date) or {}
    status = str(entry.get("status") or "missing")
    signal_date = str(entry.get("signal_date") or "")
    label = ("%s收盘数据" % _mmdd(signal_date)) if signal_date else "上一交易日收盘数据"
    note = "%s%s" % (label, STATUS_TEXT.get(status, status))
    if status in VERIFIED:
        generation = verified_plan_generation(project_root, signal_date, str(action_date), settings)
        if generation and entry.get("plan_generation") == generation:
            return {"enabled": True, "allowed": True, "decided": True, "status": status, "reason": "", "note": note}
        status = "plan_pending"
        note = "%s%s" % (label, STATUS_TEXT[status])
    decided = status in ("failed", "unavailable") or _cutoff_passed(settings, action_date, now)
    detail = str(entry.get("summary") or "")
    reason = "%s（%s%s），按规则%s ACE、M不开新仓" % (
        REASON_PREFIX, note, ("：" + detail) if detail else "", _mmdd(str(action_date)))
    return {"enabled": True, "allowed": False, "decided": decided, "status": status, "reason": reason, "note": note}


def is_close_data_reason(reason: str) -> bool:
    return str(reason or "").startswith(REASON_PREFIX)


def stop_label(reason: str) -> str:
    """播报里不开新仓原因的简称：收盘数据核对，或方案甲停手。"""
    return REASON_PREFIX if is_close_data_reason(reason) else "方案甲停手"


def plan_notice(config: dict[str, Any] | None, project_root: Path, action_date: str, *,
                ace_gate_ok: bool = True) -> tuple[str, str]:
    """计划推送用：(“【收盘数据】……”一行, 已判定不通过时的不开仓原因)；配置没打开返回 ('', '')。
    ace_gate_ok=False（方案甲判定本身已无效）时不再叠加收盘数据的原因，标题照旧写方案甲。"""
    try:
        gate = close_data_gate(config, project_root, action_date)
    except Exception as exc:  # noqa: BLE001 - 读不了就按没核对通过处理
        reason = "%s（核对结果读不了：%s），ACE、M不开新仓" % (REASON_PREFIX, exc)
        return "【收盘数据】核对结果读不了，ACE、M按规则不开新仓。", reason if ace_gate_ok else ""
    if not gate["enabled"]:
        return "", ""
    if gate["allowed"]:
        return "【收盘数据】%s。" % gate["note"], ""
    if gate["decided"]:
        return "【收盘数据】%s，ACE、M不开新仓。" % gate["note"], gate["reason"] if ace_gate_ok else ""
    return "【收盘数据】%s；核对通过才开仓（ACE、M）。" % gate["note"], ""


def live_open_gate(config: dict[str, Any] | None, project_root: Path, action_date: str, base_check: Any,
                   now: _dt.datetime | None = None) -> Any:
    """ACE组合状态机用：方案甲判定之外再加收盘数据核对；核对没通过按判定无效（fail-closed，A/C/E/D都不开）处理。"""
    gate = close_data_gate(config, project_root, action_date, now=now)
    if gate["allowed"]:
        return base_check
    from src.equity_curve_stop import LiveGateCheck

    return LiveGateCheck(False, gate["reason"], str(Path(project_root) / STATUS_PATH), {})
