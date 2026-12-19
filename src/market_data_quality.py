"""盘后与研究共享的行情校验。仅返回核验结果，不改原表，不进入交易门禁。"""
from __future__ import annotations

import hashlib
import math
import re
from datetime import datetime

import numpy as np
import pandas as pd

from src.strategy_l import A_SHARE_CODE


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def trading_date(value) -> str:
    day = str(value)
    if len(day) != 8 or not day.isdigit() or datetime.strptime(day, "%Y%m%d").strftime("%Y%m%d") != day:
        raise ValueError("日期格式错误")
    return day


def unique_day(frame, day, *, keys=("ts_code",)):
    """检查之前不按代码转字典。含上榜原因的明细允许同股多个不同原因。"""
    if frame.empty or not frame["trade_date"].astype(str).eq(trading_date(day)).all():
        raise ValueError(f"{day} 空表或行内日期不符")
    if not frame.ts_code.astype(str).str.fullmatch(r"\d{6}\.(?:SH|SZ|BJ)").all():
        raise ValueError(f"{day} 证券代码或市场标识非法")
    if frame[list(keys)].isna().any().any() or frame.duplicated(list(keys)).any():
        raise ValueError(f"{day} 键缺失或重复，不能按行顺序覆盖")


def numeric(frame, fields):
    cols = list(fields)
    values = frame[cols].apply(pd.to_numeric, errors="coerce")
    if not np.isfinite(values.to_numpy(dtype=float)).all():
        raise ValueError("缺失或非有限值 " + ",".join(cols))
    return values


def prices(frame, day):
    """接收项目日线格式（含 QMT 转换后的手、千元），不接受原始 tick。"""
    unique_day(frame, day)
    bars = numeric(frame, ["open", "high", "low", "close", "pre_close", "vol", "amount"])
    if ((bars.iloc[:, :5] <= 0).any().any() or (bars.low > bars[["open", "close"]].min(axis=1)).any()
            or (bars.high < bars[["open", "close"]].max(axis=1)).any()):
        raise ValueError(f"{day} 日线价格或高低价区间异常")
    if ((bars.vol < 0) | (bars.amount < 0) | ((bars.vol == 0) != (bars.amount == 0))).any():
        raise ValueError(f"{day} 成交量额不自洽")
    if "pct_chg" in frame:
        change = numeric(frame, ["pct_chg"]).pct_chg
        if ((change - (bars.close / bars.pre_close - 1) * 100).abs() > .010001).any():
            raise ValueError(f"{day} 涨跌幅与昨收不符")
    bars["shares"] = bars.vol * 100
    bars["yuan"] = bars.amount * 1000
    price = bars.yuan / bars.shares.where(bars.shares > 0)
    bars["outside"] = (price < bars.low - .010001) | (price > bars.high + .010001)
    bars.index = frame.ts_code
    return bars


def pool(frame, day):
    unique_day(frame, day)
    values = numeric(frame, ["close", "fd_amount", "first_time", "last_time", "open_times", "limit_times"])
    if (not frame["limit"].eq("U").all() or (values.close <= 0).any() or (values.fd_amount < 0).any()
            or (values.limit_times < 1).any() or (values.open_times < 0).any()
            or (values.first_time > values.last_time).any()
            or (values[["first_time", "last_time", "limit_times", "open_times"]] % 1 != 0).any().any()):
        raise ValueError(f"{day} 涨停池数值或板次异常")
    for name in ["first_time", "last_time"]:
        t = values[name]
        if ((t < 92500) | (t > 150000) | (t % 100 >= 60) | ((t // 100) % 100 >= 60)).any():
            raise ValueError(f"{day} {name} 时间无效")
    values.index = frame.ts_code
    return values


def compare_pools(qmt, reference, day):
    a, b = pool(qmt, day), pool(reference, day)
    common = a.index.intersection(b.index)
    result = {"qmt_only": sorted(a.index.difference(b.index)), "reference_only": sorted(b.index.difference(a.index))}
    for key in a:
        left, right = a.loc[common, key], b.loc[common, key]
        tol = .005 if key == "close" else .000001 if key == "fd_amount" else 0
        changed = (left - right).abs() > tol
        result[key] = {code: [float(left[code]), float(right[code])] for code in common[changed]}
    return result


def listed_by_day(master: pd.DataFrame, day: str):
    """只按明确上市日判定。缺行、未来上市和日期冲突均不能用首根日线推定。"""
    trading_date(day)
    if master.empty or master.ts_code.isna().any() or master.ts_code.duplicated().any():
        raise ValueError("证券基础表缺失或重复")
    if "list_status" in master:
        archived = master.list_status.eq("D") & master.ts_code.astype(str).str.fullmatch(r"T\d{6}\.(?:SH|SZ)")
        master = master.loc[~archived]
    if not master.ts_code.astype(str).str.fullmatch(r"\d{6}\.(?:SH|SZ|BJ)").all():
        raise ValueError("证券基础表代码异常")
    dates = {}
    for code, date in zip(master.ts_code, master.list_date):
        if pd.notna(date) and str(date) and trading_date(date) <= day:
            dates[code] = str(date)
    return dates


def listing_review(daily, local, fresh, day):
    base, today = listed_by_day(local, day), listed_by_day(fresh, day)
    active = set(daily.ts_code)
    conflicts = {c for c in base.keys() & today.keys() if base[c] != today[c]}
    lost = (active & base.keys()) - today.keys()
    missing = active - base.keys()
    # 仅在审核副本中合并，现有记录的冲突仍按待核处理。
    revised = {**today, **base}
    return revised, dict(missing_local=sorted(missing), added=sorted(missing & today.keys()),
                         unresolved=sorted(active - revised.keys()), conflicting=sorted(conflicts & active),
                         absent_fresh=sorted(lost))


def market_scope(day, bars, list_dates):
    """仅研究/复核用，隔离上市前和上市日不可证的北交所行。"""
    day = trading_date(day)
    accepted, excluded = {}, {}
    for code, bar in bars.items():
        if not A_SHARE_CODE.fullmatch(code):
            continue
        if code.endswith(".BJ"):
            listed = str(list_dates.get(code) or "")
            if len(listed) != 8 or not listed.isdigit() or listed > day:
                excluded[code] = "missing" if not listed or not listed.isdigit() else "pre_listing"
                continue
            trading_date(listed)
        accepted[code] = bar
    return accepted, excluded


OPENING_SOURCES = ("stk_auction_o", "stk_auction")


def opening_bar(row, day, code, opening):
    """独立竞价成交量为股、金额为元。未知不等于零成交。"""
    if str(row["trade_date"]) != trading_date(day) or row["ts_code"] != code or not re.fullmatch(r"\d{6}\.(?:SH|SZ|BJ)", code):
        raise ValueError("竞价日期或代码不一致")
    if row.get("phase") != "09:25" or row.get("source") not in OPENING_SOURCES:
        raise ValueError("需独立开盘竞价来源和阶段")
    p, v, a = (float(row[k]) for k in ("price", "shares", "yuan"))
    # 历史 stk_auction 有整元和约六位有效数字的金额。限整元记录且隐含单价同分。
    # 不把这一精度用于 stk_auction_o 或原始分钟行，成交额仍保留来源数值。
    rounded = row["source"] == "stk_auction" and a.is_integer()
    tolerance = max(.50, a * .000005) if rounded else max(.02, a * 1e-8)
    if (not all(math.isfinite(x) for x in (opening, p, v, a)) or min(p, v, a, opening) <= 0
            or not v.is_integer() or abs(p - opening) > (.000101 if rounded else .000001)
            or abs(a - v * opening) > tolerance or abs(a / v - opening) >= .005):
        raise ValueError(f"{day} {code} 独立竞价价格或成交量额不符")
    return [opening, opening, opening, opening, int(v), a]


def auction_rows(frame, day, daily, source="stk_auction_o"):
    """按原始接口读取，禁止对同一批次任意猜测字段和单位。"""
    if source not in OPENING_SOURCES:
        raise ValueError("未知竞价来源")
    unique_day(frame, day)
    result, errors = {}, []
    for raw in frame.itertuples(index=False):
        code = raw.ts_code
        if code not in daily.index:
            errors.append(code)
            continue
        row = dict(ts_code=code, trade_date=day, phase="09:25", source=source,
                   price=raw.open if source == "stk_auction_o" else raw.price, shares=raw.vol, yuan=raw.amount)
        try:
            p, _, _, _, v, a = opening_bar(row, day, code, float(daily.at[code, "open"]))
            if source == "stk_auction_o" and any(
                not math.isclose(float(getattr(raw, field, p)), p, abs_tol=.000001)
                for field in ("high", "low", "close")
            ):
                raise ValueError("竞价价格不唯一")
            if v > daily.at[code, "shares"] + .001 or a > daily.at[code, "yuan"] + .01:
                raise ValueError("竞价成交大于全天")
            result[code] = dict(row, shares=v, yuan=a, price=float(row["price"]), open=p,
                                amount_residual=round(a - p * v, 6))
        except (TypeError, ValueError):
            errors.append(code)
    return result, sorted(errors)
