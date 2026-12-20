"""按订单键核验终态。行情估计独立于结果，不按请求量累计成交。"""
from __future__ import annotations

import csv
from datetime import datetime
from collections import defaultdict
import math
import re

from research.fill_audit.windows import EvidencePolicy, assess, valid, vwap
from src.market_data_quality import opening_bar, trading_date

KEY = ("日期", "申请时间", "策略", "代码", "方向")
FIELDS = KEY + ("限价", "申请股数", "终态", "成交股数", "成交额")
TERMINAL = {"FILLED", "CANCELLED", "REJECTED", "PARTIAL_CANCELLED"}
LEGACY = dict(业务日="日期", 意图时间_北京="申请时间", 请求股数="申请股数",
              最终状态="终态", 错误类别="原因分类")


def number(raw, *, shares=False):
    value = float(raw)
    if not math.isfinite(value) or value < 0 or (shares and not value.is_integer()):
        raise ValueError("非有限数、负数或非整数股数")
    return int(value) if shares else value


def load_orders(path):
    result = {}
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        cols = [LEGACY.get(k, k) for k in reader.fieldnames or ()]
        if set(FIELDS) - set(cols) or len(set(cols)) != len(cols):
            raise ValueError("委托核对表缺列或重复列")
        for raw in reader:
            row = {LEGACY.get(k, k): v for k, v in raw.items()}
            key = tuple(row[k] for k in KEY)
            day, stamp, leg, code, side = key
            trading_date(day)
            if (not re.fullmatch(r"\d{6}\.(SH|SZ|BJ)", code) or leg not in tuple("ACML")
                    or side not in ("BUY", "SELL") or not row["终态"]
                    or datetime.strptime(stamp, "%H:%M:%S").strftime("%H:%M:%S") != stamp):
                raise ValueError(f"{key} 标识或时间错误")
            if key in result:
                raise ValueError(f"{key} 重复或同秒无法唯一匹配")
            for col in FIELDS[5:]:
                if col != "终态":
                    row[col] = number(row[col], shares=col.endswith("股数"))
            n, q, cash = row["成交股数"], row["申请股数"], row["成交额"]
            status, price = row["终态"], row["限价"]
            if (not q or not price or n > q or bool(n) != bool(cash)
                    or (status == "REJECTED" and n) or (status == "FILLED" and n != q)
                    or (status == "PARTIAL_CANCELLED" and not 0 < n < q)
                    or (n and ((cash - price * n) * (1 if side == "BUY" else -1) > .011))):
                raise ValueError(f"{key} 数量、金额、限价或状态不自洽")
            result[key] = row
    if not result:
        raise ValueError("空委托表")
    return result


def check_mirror(orders, mirror):
    if orders.keys() != mirror.keys():
        raise ValueError("两表委托键不一致")
    for key, row in orders.items():
        for col in FIELDS[5:]:
            a, b = row[col], mirror[key][col]
            if a != b and not (col in ("限价", "成交额") and abs(a - b) < 1e-6):
                raise ValueError(f"{key} 两表{col}不一致")


def unknown(stage, reason):
    return dict(阶段=stage, 原估成交=None, 复核估计=None, 证据=reason)


def estimate(stage, before, after, why, old=None, new=None):
    return dict(阶段=stage, 原估成交=before, 复核估计=after, 证据=why,
                首价代理=old if before else None, 均价代理=new if after else None)


def clock(t):
    return "%02d:%02d" % divmod(t, 60)


def predict(key, limit, size, bar, *, channel=""):
    """只接收申报字段和市场记录，完整分钟供事后估价，用不到回报。"""
    day, stamp, leg, code, side = key
    buy = side == "BUY"
    m = bar.get("m", {})
    if buy and "09:15" <= stamp < "09:25":
        raw = bar.get("auction")
        if isinstance(raw, list) and len(raw) == 3:
            raw = dict(trade_date=day, ts_code=code, source="stk_auction", phase="09:25",
                       price=raw[0], shares=raw[1], yuan=raw[2])
        if not isinstance(raw, dict) or not m.get("09:30"):
            return unknown("竞价", "缺独立竞价或开盘价")
        try:
            r = opening_bar(raw, day, code, m["09:30"][0])
        except (KeyError, TypeError, ValueError, IndexError):
            return unknown("竞价", "竞价量额未通过")
        ok = r[0] < limit - 1e-6 and r[4] >= size
        return estimate("竞价", ok, ok, "独立竞价价量", r[0], r[0])
    if buy and "09:25" <= stamp < "09:30":
        return unknown("旧预挂", "不纳入现规则")
    if not buy and (channel == "盘中止盈" or "09:15" <= stamp < "09:25"):
        # 事后按既有止盈截止时点核查。未带通道的盘前卖单按本项目的止盈单处理。
        if stamp >= "09:25":
            return unknown("止盈", "盘中补挂时点待核对")
        bars = [m.get(clock(i)) for i in (*range(570, 691), *range(781, 886))]
        if not all(valid(r) for r in bars):
            return unknown("止盈", "分钟缺失或异常")
        ok = any(r[4] and r[1] > limit + 1e-6 for r in bars)
        price = max(limit, bars[0][0]) if bars[0][4] else limit
        return estimate("止盈", ok, ok, "止盈穿价", price, price)
    if not buy and "14:57" <= stamp < "15:00":
        close = [m[t] for t in ("15:00", "15:01") if t in m and valid(m[t]) and m[t][4]]
        if not close or any(abs(r[3] - close[-1][3]) > .005 or abs(r[3]*r[4]-r[5]) > .011 for r in close):
            return unknown("收盘竞价", "收盘竞价量价不明")
        price = close[-1][3]
        ok = price > limit + 1e-6 and sum(r[4] for r in close) >= size
        return estimate("收盘竞价", ok, ok, "收盘竞价量价", price, price)
    if not (buy and "09:30" <= stamp < "10:30" or not buy and "14:55" <= stamp < "14:57"):
        return unknown("其他", "未覆盖时段")
    stage = "补仓" if buy else "尾盘"
    start = int(stamp[:2]) * 60 + int(stamp[3:5])
    length = 1 if not buy else 5 if start == 570 else 2 if leg in ("A", "C") else 1
    rows = [m.get(clock(start+j)) for j in range(1, length+1)]
    if not all(valid(r) for r in rows):
        return unknown(stage, "缺少有效分钟")
    hit = [r for r in rows if r[4] and (r[2] <= limit + 1e-8 if buy else r[1] >= limit - 1e-8)]
    before = sum(r[4] for r in hit) >= size
    first = (min if buy else max)(limit, hit[0][0]) if hit else None
    if not buy:
        return estimate(stage, before, before, "尾盘触价" if before else "无足量触价",
                        first, max(limit, vwap(hit[0])) if before else None)
    vetted, why = assess(code, limit, rows[0], rows, EvidencePolicy(inner=False))
    after = sum(r[4] for r in vetted) >= size
    return estimate(stage, before, after, why or ("有穿价证据" if after else "量不足"),
                    first, min(limit, vwap(vetted[0])) if after else None)


def reconcile(orders, bars, mirror=None):
    if mirror is not None:
        check_mirror(orders, mirror)
    details, groups = [], defaultdict(list)
    for key, r in sorted(orders.items()):
        d, _, leg, c, side = key
        pred = predict(key, r["限价"], r["申请股数"], bars.get(d+'|'+c, {}),
                       channel=r.get("通道") or (mirror or {}).get(key, {}).get("通道", ""))
        done = r["终态"] in TERMINAL
        n, cash = r["成交股数"], r["成交额"]
        actual = cash / n if done and n else None
        row = {k:r[k] for k in FIELDS}
        row.update(pred, 版本=r.get("版本") or "未知", 原因分类=r.get("原因分类") or "",
                   终态已知=done, 实际均价=actual)
        for name, field in [("原", "原估成交"), ("复核", "复核估计")]:
            comparable = done and pred[field] is not None
            row[name+"多算"] = pred[field] and not n if comparable else None
            row[name+"漏算"] = not pred[field] and bool(n) if comparable else None
        for field in ("首价代理", "均价代理"):
            row[field+"误差bp"] = 1e4*(pred[field]/actual - 1) if actual and pred.get(field) else None
        details.append(row)
        groups[d, c, leg, side].append(row)
    totals = []
    for (d, c, leg, side), items in groups.items():
        done = all(i["终态已知"] for i in items)
        n = sum(i["成交股数"] for i in items)
        cash = sum(i["成交额"] for i in items)
        totals.append(dict(日期=d, 代码=c, 策略=leg, 方向=side, 委托数=len(items), 终态已知=done,
                           成交股数=n if done else None, 成交额=cash if done else None,
                           加权成交价=cash/n if done and n else None))
    return details, totals


def verify_trades(totals, trades):
    """仅比对同区间、同一账户、完整的逐笔对账表。拆分退出跨日须另行核实。"""
    expected = {}
    for trade in trades:
        for side, date_field, price_field in (("BUY", "开仓日", "均价"), ("SELL", "平仓日", "卖出均价")):
            if side == "SELL" and not trade[date_field]:
                continue
            key = trading_date(trade[date_field]), trade["股票"], trade["策略"], side
            if key in expected:
                raise ValueError(f"逐笔对账表重复 {key}")
            expected[key] = number(trade["股数"], shares=True), number(trade[price_field])
    for r in totals:
        if not r["终态已知"]:
            raise ValueError("委托未终结，无法断言逐笔成交对齐")
        if not r["成交股数"]:
            continue
        key = r["日期"], r["代码"], r["策略"], r["方向"]
        qty, price = expected.pop(key, (None, None))
        if r["成交股数"] != qty or abs(r["加权成交价"] - price) > 1e-6:
            raise ValueError(f"成交股数或均价不符 {key}")
    if expected:
        raise ValueError("逐笔对账表有未匹配记录")


def exit_comparison(details, totals, bars):
    result = []
    for row in totals:
        if row["方向"] != "SELL" or not row["成交股数"]:
            continue
        d, c, leg = row["日期"], row["代码"], row["策略"]
        stages = {r["阶段"] for r in details if r["方向"] == "SELL" and r["成交股数"]
                  and (r["日期"], r["代码"], r["策略"]) == (d, c, leg)}
        if not stages <= {"尾盘", "收盘竞价"}:
            continue
        record = dict(row, 成交阶段="/".join(sorted(stages)))
        m = bars.get(d+'|'+c, {}).get("m", {})
        for label, stamp in (("首价", "14:56"), ("均价", "14:56"), ("收盘", "15:00")):
            r = m.get(stamp)
            if valid(r) and r[4]:
                proxy = vwap(r) if label == "均价" else r[0 if label == "首价" else 3]
                record[label+"误差bp"] = (proxy/row["加权成交价"] - 1) * 10000
                record[label+"误差元"] = (proxy-row["加权成交价"]) * row["成交股数"]
        result.append(record)
    return result
