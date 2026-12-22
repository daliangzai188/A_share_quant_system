"""盘后只读复核。所有新增输出都在报告目录，缺输入与无候选是不同状态。"""
from __future__ import annotations

import io
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from qmt_native_phase0 import qn_market_replay as replay
from qmt_native_phase0.qn_state_sink import read_committed_snapshot
from src.limit_source_quality import (
    PRICE_FIELDS, STOP_FIELDS, confirmed_placeholders, possible_placeholder, suspended_placeholder_mask,
)
from src.market_data_quality import (
    OPENING_SOURCES, auction_rows, compare_pools, digest, listed_by_day, listing_review, numeric, prices, trading_date, unique_day,
)
from src.portfolio_ace_m import L_LEG, REPORT_LEGS
from src.strategy_l import NameHistory

BJ = timezone(timedelta(hours=8))
META = "stock_basic/stock_basic_all.csv"
NAMES = "namechange/namechange_all.csv"
TYPES = dict(trade_date=str, side=str, ts_code=str)
CONTRACT = dict(version=1, timezone="Asia/Shanghai", adjustment="unadjusted", price="CNY", tick="0.01",
                daily={"vol": "lots_100", "amount": "kCNY", "phase": "close"},
                stk_auction_o={"vol": "shares", "amount": "CNY", "phase": "09:25"},
                stk_auction={"vol": "shares", "amount": "CNY", "phase": "09:25"},
                normalized={"shares": "shares", "yuan": "CNY"}, usage="review_only")


def clock():
    return datetime.now(BJ).isoformat(timespec="seconds")


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def archive(folder, stem, content, batch):
    """同一内容保留首次接收时间，不同批次各留一份。"""
    key = folder / "versions" / (stem + "_" + batch + ".json")
    if not key.exists():
        save(key.parent, key.name, content)
    save(folder, stem + ".json", content)


def save(folder, name, obj):
    folder.mkdir(parents=True, exist_ok=True)
    data = encode(obj)
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
        tmp = Path(f.name)
    try:
        tmp.write_bytes(data)
        os.replace(tmp, folder / name)
    finally:
        tmp.unlink(missing_ok=True)
    return digest(data)


class Inputs:
    """有历史清单时核验原件。没有时留存首次读到的版本，不补写生产清单。"""
    def __init__(self, root):
        self.root = root
        self.raw = root / "data/raw"
        self.hashes, self.manifests, self.unverified = {}, {}, []

    def read(self, path):
        data = path.read_bytes()
        key = path.relative_to(self.root).as_posix()
        checksum = digest(data)
        if self.hashes.setdefault(key, checksum) != checksum:
            raise ValueError("核验过程中输入版本改变 " + key)
        return data

    def table(self, path):
        return pd.read_csv(io.BytesIO(self.read(self.raw / path)), dtype=str)

    def frame(self, name, day):
        path = self.raw / name / (day + ".csv")
        data = self.read(path)
        frame = pd.read_csv(io.BytesIO(data), dtype=TYPES)
        if name in ("daily", "daily_basic", "limit_list", "adj_factor"):
            if name not in self.manifests:
                manifest = path.with_name("manifest.json")
                self.manifests[name] = json.loads(self.read(manifest)) if manifest.is_file() else {}
            entry = self.manifests[name].get(day)
            if entry is None:
                self.unverified.append(name + "/" + day)
            elif (entry.get("sha256") != digest(data) or entry.get("rows") != len(frame)
                  or entry.get("bytes", len(data)) != len(data)):
                raise ValueError("原始清单与文件内容不符 " + name + "/" + day)
        return frame

    def verify(self):
        for key, checksum in self.hashes.items():
            if digest((self.root / key).read_bytes()) != checksum:
                raise ValueError("核验过程中输入版本改变 " + key)


def snapshot(base, day, read=read_committed_snapshot):
    key, gate = "data/raw/limit_list/" + day + ".csv", "data/state/close_data_check.json"
    stamp, files = read(str(base / "state/live"), [key, gate])
    saved = datetime.fromisoformat(stamp)
    if saved.tzinfo:
        saved = saved.astimezone(BJ)
    start = datetime.strptime(trading_date(day), "%Y%m%d").replace(hour=15, minute=5)
    # 快照保存时间可跨零点。仍须是指定的文件和逐行交易日期，次日盘前截止。
    if not start <= saved.replace(tzinfo=None) < start + timedelta(hours=18, minutes=10) or not files.get(key):
        raise ValueError("缺当日收盘后的已提交快照")
    checks = json.loads(files.get(gate, b"{}")).get("days", {})
    status = checks.get(day, {}).get("status", "unknown")
    return files[key], {"saved_at": stamp, "sha256": digest(files[key]), "close_status": status}


def provider(root, config):
    from src.secret_config import load_tushare_token
    token = load_tushare_token(config, project_root=root)
    if not token:
        raise RuntimeError("无核验接口令牌")
    import tushare
    return tushare.pro_api(token, timeout=8)


def check_limit(frame, day, bars):
    unique_day(frame, day)
    skip = suspended_placeholder_mask(frame, set(bars.index))
    valid = frame.loc[~skip]
    return valid, sorted(frame.loc[skip, "ts_code"])


def match_close(frame, bars):
    rows = frame.set_index("ts_code")
    close = numeric(rows, ["close"]).close
    if (not rows.index.isin(bars.index).all() or
            (close - bars.close.reindex(rows.index)).abs().gt(.005).any()):
        raise ValueError("缺对应日线或收盘价不一致")


def _review_limit_copy(reference, day, bars, basic, client):
    """只清理复核副本。QMT 的独立涨停池不能用参考源的证据删行。"""
    rows = reference.to_dict("records")
    if not any(map(possible_placeholder, rows)):
        return reference, {}
    if client is None:
        raise ValueError("停牌占位缺少交易日行情依据")
    bands = client.stk_limit(trade_date=day, fields=PRICE_FIELDS)
    stops = client.suspend_d(trade_date=day, fields=STOP_FIELDS)
    proof = confirmed_placeholders(day, rows, set(bars.index), basic, bands, stops)
    return reference.loc[~reference.ts_code.isin(proof)], proof


def acm(inputs, dates, daily, bars, basic, base, config, listed, revised, names, new_names, out, read, client=None):
    day = dates[-1]
    for key in ("config/config.json", "config/strategy_config.json", "data/processed/fill_rate_table.csv",
                "data/processed/fill_rate_fallback.csv"):
        inputs.read(inputs.root / key)
    for d in dates[-3:-1]:
        unique_day(inputs.frame("daily_basic", d), d)
    q, out["qmt"] = snapshot(base, day, read)
    parsed = pd.read_csv(io.BytesIO(q), dtype=TYPES)
    out["qmt"]["pool_origin"] = (sorted(set(parsed.limit_data_source.astype(str)))
                                 if "limit_data_source" in parsed else [])
    real, ignored = check_limit(parsed, day, bars)
    original = inputs.frame("limit_list", day)
    unique_day(original, day)
    reference, proof = _review_limit_copy(original, day, bars, basic, client)
    if proof:
        out["suspended_placeholders"] = list(proof.values())
    out["placeholders"] = {"qmt": ignored, "tushare": sorted(proof)}
    out["pools"] = compare_pools(real, reference, day)
    out["daily_close_diffs"] = {}
    for source, frame in (("QMT", real), ("Tushare", reference)):
        close = numeric(frame.set_index("ts_code"), ["close"]).close
        ref = bars.close.reindex(close.index)
        diff = sorted(close.index[ref.isna() | (close - ref).abs().gt(.005)])
        if diff:
            out["daily_close_diffs"][source] = diff
            out["pending"][source + "涨停池与日线收盘价"] = "mismatch"
            if ref.isna().any():
                raise ValueError("涨停股缺当日日线")
    if out["qmt"]["pool_origin"] != ["qmt_native"]:
        out["pending"]["涨停池独立来源"] = "origin"
    sides = {}
    changes = {}
    for key, limits in (("qmt", real), ("tushare", reference)):
        a = replay.ac(inputs.root, day, limits.to_csv(index=False).encode())
        a["M"] = replay.m(dates, daily, limits, basic, listed, names, config)
        sides[key] = a
        if revised is not None:
            reviewed = replay.m(dates, daily, limits, basic, revised, new_names, config)
            if reviewed != a["M"]:
                changes["M_" + key] = [a["M"], reviewed]
    out["acm"] = sides
    changes.update(replay.compare_orders(sides["qmt"], sides["tushare"]))
    out["changes"].update(changes)


def l_checks(inputs, dates, daily, bars, basic, listed, revised, names, new_names, out):
    day = dates[-1]
    pair = replay.validate_pair((inputs.frame("top_list", day), inputs.frame("top_inst", day)), day, False)
    board = pair[0][pair[0].ts_code.str.fullmatch(replay.A_SHARE_CODE, na=False)]
    match_close(board, bars)
    both = {"tushare": pair}
    try:
        raw = json.loads(inputs.read(inputs.raw / "strategy_l_eastmoney" / (day + ".json")))
        if raw["signal_date"] != day:
            raise ValueError("东财批次日期不符")
        public = replay.validate_pair((pd.DataFrame(raw["top_list"]), pd.DataFrame(raw["top_inst"])), day, True)
        out["board_gap"] = replay.board_gap(pair, public)
        both["eastmoney"] = public
    except Exception as exc:
        incomplete(out, "东方财富龙虎榜", exc)
    needed = {c for info, _ in both.values() for c in info.ts_code}
    out["listed_missing_on_board"] = sorted(needed & set(out["missing_local"]))
    history = replay.l_history(inputs, dates, daily, needed)
    sides, checked = {}, {}
    for key, source in both.items():
        sides[key], _ = replay.l(dates, history, source, basic, listed, names, isolate=False)
        checked[key], out["bj_excluded"] = replay.l(
            dates, history, source, basic, revised or listed, new_names, isolate=True)
        gap = replay.compare_orders(sides[key], checked[key])
        out["changes"].update({k + "_" + key: v for k, v in gap.items()})
    out["l"], out["l_checked"] = sides, checked
    if "eastmoney" in sides:
        out["changes"].update(replay.compare_orders(sides["tushare"], sides["eastmoney"]))
        out["changes"].update({k + "_checked": v for k, v in
                               replay.compare_orders(checked["tushare"], checked["eastmoney"]).items()})


def incomplete(out, item, exc):
    # 外部接口异常可能回显请求参数，日志和推送不写原文。
    out["pending"][item] = type(exc).__name__
    if isinstance(exc, ValueError) and item in ("基础行情", "复权因子", "A/C/M候选", "L候选", "输入版本变化"):
        out.setdefault("diagnostics", {})[item] = str(exc)[:130]
    print("MARKET_REVIEW_PENDING", item, type(exc).__name__, flush=True)


def refresh(client, table, daily, day, folder, out):
    fresh = client.stock_basic(exchange="", list_status="L", fields="ts_code,name,list_date,list_status")
    if (fresh.empty or not fresh.list_status.eq("L").all() or fresh[["name", "list_date"]].isna().any().any()
            or fresh.name.astype(str).str.strip().eq("").any()):
        raise ValueError("上市清单为空或字段不全")
    updated, coverage = listing_review(daily, table, fresh, day)
    out["listings"] = coverage
    if coverage["absent_fresh"] or coverage["unresolved"] or coverage["conflicting"]:
        raise ValueError("上市清单缺行或有冲突")
    latest = fresh[fresh.list_date.astype(str) <= day].sort_values("ts_code")
    data = latest[["ts_code", "name", "list_date", "list_status"]].to_dict("records")
    out["fresh_sha256"] = digest(encode(data))
    archive(folder, "stock_basic_" + day, dict(source="stock_basic", trade_date=day,
         observed_at=clock(), records=data, sha256=out["fresh_sha256"], review_only=True), out["fresh_sha256"])
    return updated, dict(zip(latest.ts_code, latest.name))


def auctions(client, bars, day, folder, out):
    source = "stk_auction_o"
    try:
        frame = client.stk_auction_o(trade_date=day, fields="trade_date,ts_code,open,high,low,close,vol,amount")
    except Exception as exc:
        out["auction_primary_error"] = type(exc).__name__
        frame = None
    if frame is None or frame.empty:
        source = "stk_auction"
        frame = client.stk_auction(trade_date=day, fields="trade_date,ts_code,price,vol,amount")
    records, failed = auction_rows(frame, day, bars, source)
    out["auction_source"] = source
    missing = sorted(set(bars.index) - set(frame.ts_code))
    out["auction"] = dict(valid=len(records), rejected=failed, missing=missing, total=len(bars))
    if not records:
        raise ValueError("独立竞价无有效记录")
    out["auction_sha256"] = digest(encode(records))
    archive(folder, "opening_auctions_" + day, dict(source=source, trade_date=day,
         observed_at=clock(), contract=CONTRACT, records=records, sha256=out["auction_sha256"],
         coverage=out["auction"]), out["auction_sha256"])


def examine(inputs, base, dates, config, folder, out, client, read):
    day = dates[-1]
    daily = {d: inputs.frame("daily", d) for d in dates[-20:]}
    for d, frame in daily.items():
        unique_day(frame, d)
    bars = prices(daily[day], day)
    out["daily"] = {"rows": len(bars), "vwap_outside": sorted(bars.index[bars.outside])}
    if len(bars) < 4000:
        raise ValueError("全市场日线不完整")
    try:
        factors = inputs.frame("adj_factor", day)
        unique_day(factors, day)
        if (numeric(factors, ["adj_factor"]).adj_factor <= 0).any() or not bars.index.isin(factors.ts_code).all():
            raise ValueError("复权因子不完整")
    except Exception as exc:
        incomplete(out, "复权因子", exc)
    try:
        if client is None:
            client = provider(inputs.root, config)
    except Exception as exc:
        incomplete(out, "资料接口", exc)
    try:
        auctions(client, bars, day, folder, out)
    except Exception as exc:
        incomplete(out, "独立竞价", exc)
    # 当日日报可能先于独立集合竞价数据发布，下一次现有盘后任务再取前一日。
    previous = dates[-2]
    if client is not None and (folder / ("market_review_" + previous + ".json")).is_file():
        try:
            old = folder / ("opening_auctions_" + previous + ".json")
            prior = json.loads(old.read_bytes()) if old.is_file() else {}
            if (prior.get("trade_date") != previous or prior.get("source") not in OPENING_SOURCES
                    or digest(encode(prior.get("records"))) != prior.get("sha256")
                    or prior.get("coverage", {}).get("missing")):
                backfill = {}
                auctions(client, prices(daily[previous], previous), previous, folder, backfill)
                out["auction_backfill"] = dict(trade_date=previous, **backfill)
        except Exception as exc:
            incomplete(out, "上日独立竞价", exc)
    table, changes = inputs.table(META), inputs.table(NAMES)
    listed = listed_by_day(table, day)
    current = dict(zip(table.ts_code, table.name))
    changes = changes[changes.start_date <= day]
    names = NameHistory(changes, current=current)
    revised, new_names = None, names
    out["missing_local"] = sorted(set(bars.index) - set(listed))
    out["name_history_missing"] = sorted(set(out["missing_local"]) - set(changes.ts_code))
    try:
        revised, extra = refresh(client, table, daily[day], day, folder, out)
        new_names = NameHistory(changes, current={**current, **extra})
    except Exception as exc:
        revised = None
        incomplete(out, "股票基础资料", exc)
    basic = inputs.frame("daily_basic", day)
    unique_day(basic, day)
    missing = sorted(set(bars.index) - set(basic.ts_code))
    out["daily"]["missing_basic"] = missing
    sizes = numeric(basic, ["total_share", "circ_mv"])
    out["daily"]["zero_circ_mv"] = sorted(basic.loc[sizes.circ_mv.eq(0), "ts_code"])
    if missing or (sizes.total_share <= 0).any() or (sizes.circ_mv < 0).any():
        raise ValueError("每日基本指标不完整")
    try:
        acm(inputs, dates, daily, bars, basic, base, config, listed, revised, names, new_names, out, read, client)
    except Exception as exc:
        incomplete(out, "A/C/M候选", exc)
    try:
        l_checks(inputs, dates, daily, bars, basic, listed, revised, names, new_names, out)
    except Exception as exc:
        incomplete(out, "L候选", exc)


def summarize(out):
    pending = list(out["pending"])
    acm_ok = "acm" in out
    dual = len(out.get("l", {})) == 2
    gaps = out["changes"]
    result = []
    for tag, ok, keys in (("/".join(REPORT_LEGS), acm_ok, REPORT_LEGS), (L_LEG, dual, (L_LEG, "branch"))):
        if ok:
            side = [k for k in gaps if k in keys]
            label = "两表" if tag != L_LEG and "涨停池独立来源" in pending else "双源"
            result.append(tag + label + ("候选有差异" if side else "候选一致"))
    if any(k.endswith(("_qmt", "_tushare", "_eastmoney", "_checked")) and not k.startswith("branch") for k in gaps):
        result.append("核验副本的候选发生变化")
    if "qmt" in out and out["qmt"]["close_status"] not in ("confirmed", "corrected"):
        result.append("收盘核对状态待确认")
    if out.get("daily", {}).get("vwap_outside"):
        result.append("量额折算均价越界%d只待核" % len(out["daily"]["vwap_outside"]))
    if out.get("daily", {}).get("zero_circ_mv"):
        result.append("流通市值为零%d只待核" % len(out["daily"]["zero_circ_mv"]))
    if out.get("missing_local"):
        added = len(out.get("listings", {}).get("added", []))
        extra = "，复核副本补齐%d只" % added if added and "股票基础资料" not in pending else ""
        result.append("本地缺%d只上市资料%s" % (len(out["missing_local"]), extra))
    if out.get("listed_missing_on_board"):
        result.append("其中上榜 " + "、".join(out["listed_missing_on_board"][:5]))
    if out.get("auction"):
        a = out["auction"]
        result.append("独立竞价可核%d/%d只" % (a["valid"], a["total"]))
    if out.get("auction_backfill"):
        backfill = out["auction_backfill"]["auction"]
        result.append("上日独立竞价可核%d/%d只" % (backfill["valid"], backfill["total"]))
    if pending:
        result.append("待核 " + "、".join(pending))
    return "行情复核（只读）" + "，".join(result) + "。"


def after_close(root, base, day, dates, config, *, client=None, read=read_committed_snapshot, folder=None):
    day = trading_date(day)
    folder = folder or root / "reports/qmt_native/market_review"
    inputs = Inputs(root)
    out = dict(trade_date=day, contract=CONTRACT, received_at=clock(), pending={}, changes={})
    try:
        if dates != sorted(set(dates)) or day not in dates:
            raise ValueError("日期不在交易日历或顺序错误")
        inputs.read(inputs.raw / "trade_calendar.csv")
        examine(inputs, base, dates[:dates.index(day) + 1], config, folder, out, client, read)
    except Exception as exc:
        incomplete(out, "基础行情", exc)
    try:
        inputs.verify()
    except Exception as exc:
        incomplete(out, "输入版本变化", exc)
        for key in ("acm", "l", "l_checked"):
            out.pop(key, None)
        out["changes"].clear()
    out["input_sha256"], out["without_source_manifest"] = inputs.hashes, inputs.unverified
    version = {k: out.get(k) for k in ("contract", "trade_date", "input_sha256", "fresh_sha256", "auction_sha256")}
    if out.get("suspended_placeholders"):
        version["suspended_placeholders"] = out["suspended_placeholders"]
    version["qmt"] = {k: v for k, v in out.get("qmt", {}).items() if k != "saved_at"}
    version["pending"] = out["pending"]
    version["changes"] = out["changes"]
    out["batch"] = digest(encode(version))
    if "qmt" in out:
        out["qmt"]["phase"] = "close"
    out["summary"] = summarize(out)
    out["completed_at"] = clock()
    archive(folder, "market_review_" + day, out, out["batch"])
    save(folder, "market_review_latest.json", out)
    return out


def notice(out):
    """只对选股序列变化发起临时复核，原始字段差异留在核验报告。"""
    from src.review_triggers import ReviewTrigger
    changes = out["changes"]
    labels = {"M_qmt": "M（QMT资料补齐前后）", "M_tushare": "M（Tushare资料补齐前后）",
              "L_tushare": "L（Tushare资料与上市范围核验前后）",
              "L_eastmoney": "L（东财资料与上市范围核验前后）",
              "L_checked": "L（资料核验后，Tushare与东财）", "L": "L（Tushare与东财）"}
    notes = []
    for leg, (x, y) in changes.items():
        if leg.startswith("branch") or leg == "AC" or x == y:
            continue
        rank = next(i for i in range(max(len(x), len(y))) if x[i:i+1] != y[i:i+1])
        label = labels.get(leg, leg + "（QMT与Tushare）")
        notes.append("%s第%d位 %s / %s" % (label, rank + 1, x[rank] if rank < len(x) else "无",
                                          y[rank] if rank < len(y) else "无"))
    if not notes:
        return None
    return ReviewTrigger("market_review:" + out["trade_date"] + ":" + out["batch"][:16], "行情",
                         "候选复算有差异，" + "，".join(notes) + "。仅提示复核，未改正式计划。")
