"""Identify untradable provider placeholders using actual daily quote coverage."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import re

import pandas as pd

PRICE_FIELDS = "ts_code,trade_date,pre_close,up_limit"
STOP_FIELDS = "ts_code,trade_date,suspend_type,suspend_timing"
MIN_DAILY_ROWS = 4000


def suspended_placeholder_mask(frame: pd.DataFrame, daily_codes: set[str]) -> pd.Series:
    """Zero-price/-100%/zero-time entries without a daily quote are not limit-ups.

    Merely missing a joined fundamental row, or a positive-price quote, cannot
    trigger this filter. Raw source records must remain preserved in the CSV.
    """
    columns = {"ts_code", "close", "pct_chg", "fd_amount", "first_time", "last_time", "open_times"}
    if columns - set(frame.columns):
        return pd.Series(False, index=frame.index)
    return (
        pd.to_numeric(frame["close"], errors="coerce").eq(0)
        & pd.to_numeric(frame["pct_chg"], errors="coerce").eq(-100)
        & pd.to_numeric(frame["fd_amount"], errors="coerce").eq(0)
        & pd.to_numeric(frame["first_time"], errors="coerce").eq(0)
        & pd.to_numeric(frame["last_time"], errors="coerce").eq(0)
        & pd.to_numeric(frame["open_times"], errors="coerce").eq(0)
        & ~frame["ts_code"].astype(str).isin(daily_codes)
    )


def _unique_day(rows, day):
    """只有同日、逐股唯一的原始行情才可用于证明缺少报价。"""
    table = {}
    for row in rows:
        code = str(row["ts_code"])
        if (str(row["trade_date"]) != day or code in table
                or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", code)):
            raise ValueError("行情日期、代码或唯一性异常")
        table[code] = row
    return table


def _number(value):
    number = float(value)
    if isinstance(value, bool) or not math.isfinite(number):
        raise ValueError("行情数值异常")
    return number


def checked_day_codes(rows, day):
    return set(_unique_day(rows, day))


def possible_placeholder(row):
    # 这里只识别取证线索，单凭涨幅绝不能删行。
    return bool(re.fullmatch(r"-100(?:\.0+)?", str(row.get("pct_chg", "")).strip()))


def confirmed_placeholders(day, rows, traded, basic, prices, stops):
    """只核实交易日行情中的异常占位。没有个股查询，不读取或生成任何候选风险结论。"""
    pool = _unique_day(rows, day)
    suspects = {code: r for code, r in pool.items() if possible_placeholder(r)}
    if not suspects:
        return {}
    basic_codes = checked_day_codes(basic.to_dict("records"), day)
    if not traded or not traded.issubset(basic_codes):
        raise ValueError("当日每日指标不完整")
    # 不能只取 S，必须排除盘中临停、复牌和矛盾记录。
    if len(stops) >= 5000:
        raise ValueError("停复牌表疑似截断")
    halted = _unique_day([r for r in stops.to_dict("records") if r["ts_code"] in suspects], day)
    bands = _unique_day(prices.to_dict("records"), day)
    proof = {}
    for code, row in sorted(suspects.items()):
        halt = halted.get(code)
        if (code in traded or code in basic_codes or not halt or halt["suspend_type"] != "S"
                or halt["suspend_timing"] not in (None, "") or row["limit"] != "U"
                or any(_number(row[k]) != 0 for k in ("fd_amount", "first_time", "last_time", "open_times"))
                or (not pd.isna(row.get("limit_amount")) and row["limit_amount"] != ""
                    and _number(row["limit_amount"]) != 0)):
            raise ValueError(f"{code} 不满足全天停牌且无交易的占位条件")
        close = _number(row["close"])
        if close == 0 and code not in bands and traded.issubset(bands):
            # 历史零价占位可能没有该股限价。仍须覆盖当日全部有报价的股票。
            previous = upper = None
        else:
            band = bands[code]
            previous, upper = _number(band["pre_close"]), _number(band["up_limit"])
            if not (0 < previous < upper and close in (0, previous)):
                raise ValueError(f"{code} 占位价格与前收不符")
        proof[code] = dict(trade_date=day, ts_code=code, close=close, pre_close=previous,
                           up_limit=upper, suspend_type="S", reason="全天停牌，无日线及每日指标，涨停源占位")
    return proof


def needs_halt_evidence(frame):
    """仅针对原始 Tushare 正价异常行。零价沿用已有规则，QMT 走独立核验。"""
    if frame.empty or not {"limit_data_source", "pct_chg", "close"}.issubset(frame.columns):
        return False
    if pd.api.types.is_numeric_dtype(frame["pct_chg"]) and -100 not in frame["pct_chg"].values:
        return False
    return any(row["limit_data_source"] == "limit_list_d" and possible_placeholder(row)
               and _number(row["close"]) > 0 for row in frame.to_dict("records"))


def _local_proof(raw, day, frame, evidence):
    def codes(folder):
        return pd.read_csv(raw / folder / (day + ".csv"), dtype=str, usecols=["ts_code", "trade_date"])

    traded = checked_day_codes(codes("daily").to_dict("records"), day)
    if len(traded) < MIN_DAILY_ROWS or not frame["limit_data_source"].eq("limit_list_d").all():
        raise ValueError("日线不完整或涨停池不是同一来源")
    return confirmed_placeholders(day, frame.to_dict("records"), traded, codes("daily_basic"),
                                  pd.DataFrame(evidence["prices"]), pd.DataFrame(evidence["stops"]))


def _evidence_digest(evidence):
    body = json.dumps(evidence, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(body).hexdigest()


def _records(frame):
    # 原生版禁用可写文件的 DataFrame.to_json。证据只需要内存记录，缺失值按原约定写 null。
    return frame.astype(object).where(frame.notnull(), None).to_dict("records")


def archive_halt_evidence(raw, day, frame, prices, stops):
    """保存出现异常当天的行情依据，离线回放也能独立重核，不改源 CSV。"""
    evidence = {"prices": _records(prices),
                "stops": _records(stops)}
    _local_proof(raw, day, frame, evidence)
    path = raw / "limit_evidence" / (day + ".json")
    path.parent.mkdir(exist_ok=True)
    payload = dict(evidence=evidence, sha256=_evidence_digest(evidence))
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":"), allow_nan=False), encoding="utf-8")
    tmp.replace(path)


def _without_evidence(raw, day, frame):
    """停复牌证据没取到时，不让一只停牌股拖垮整天的计算：本地日线和每日指标都完整、又都没有这只股票，
    只剔除这一行并记警告（和零价占位的旧规则同一标准）。证明不了的仍然报错。"""
    def codes(folder):
        return checked_day_codes(pd.read_csv(raw / folder / (day + ".csv"), dtype=str,
                                             usecols=["ts_code", "trade_date"]).to_dict("records"), day)

    traded, basic = codes("daily"), codes("daily_basic")
    suspects = {str(row["ts_code"]) for row in frame.to_dict("records") if possible_placeholder(row)}
    if len(traded) < MIN_DAILY_ROWS or not traded.issubset(basic) or suspects & basic:
        raise ValueError(day + " 涨停源异常，缺少停复牌证据，本地行情也不能证明是停牌占位")
    remaining = frame.loc[~frame.ts_code.astype(str).isin(suspects)].copy()
    if remaining.empty:
        raise ValueError(day + " 排除占位后涨停池为空")
    logging.getLogger(__name__).warning(
        "%s 停复牌证据还没取到，只剔除当天没有行情的占位 %s，其余照常计算；下次采集会补取证据",
        day, "、".join(sorted(suspects)))
    return remaining


def checked_local_pool(raw, day, frame, *, strict=False):
    """正价占位必须能用当日日线、每日指标与留存的停复牌和限价表再次证明。strict 供采集端判断证据要不要补取。"""
    if not needs_halt_evidence(frame):
        return frame
    path = raw / "limit_evidence" / (day + ".json")
    if not path.is_file():
        if strict:
            raise ValueError(day + " 涨停源异常，缺少停复牌证据")
        return _without_evidence(raw, day, frame)
    payload = json.loads(path.read_bytes())
    if payload["sha256"] != _evidence_digest(payload["evidence"]):
        raise ValueError(day + " 停复牌行情依据损坏")
    verified = _local_proof(raw, day, frame, payload["evidence"])
    remaining = frame.loc[~frame.ts_code.isin(verified)].copy()
    if remaining.empty:
        raise ValueError(day + " 排除占位后涨停池为空")
    return remaining
