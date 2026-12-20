"""仅供候选通知使用的事前财务证据。未连到交易风控或候选排序。"""
from __future__ import annotations

import datetime as dt
import math
import re

from qmt_native_phase0.qn_c_risk_evidence import AUDIT_OK, EvidenceError, _date, _need

LATE_SESSIONS = 5
MOVE_SESSIONS = 10
MOVE_DATES = 2
RECENT_DAYS = 90
STATEMENT = ("ts_code", "ann_date", "f_ann_date", "end_date", "report_type")
FIELDS = {
    "income": STATEMENT + ("n_income_attr_p",),
    "balancesheet": STATEMENT + ("total_hldr_eqy_exc_min_int",),
    "forecast": ("ts_code", "ann_date", "first_ann_date", "end_date", "net_profit_min", "net_profit_max"),
}
LABELS = {"income": "利润表", "balancesheet": "资产负债表", "forecast": "业绩预告"}


def _amount(value):
    if value is None or value == "" or isinstance(value, bool):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _row(api, row, aliases, signal):
    _need(row["ts_code"] in aliases, "证券不匹配")
    period, announced = row["end_date"], row["ann_date"]
    _date(period)
    _date(announced)
    if announced >= signal:
        return None
    if api == "forecast":
        first = row.get("first_ann_date")
        if first:
            _need(_date(first) <= _date(announced), "预告日期冲突")
        bounds = [_amount(row[k]) for k in ("net_profit_min", "net_profit_max")]
        # 预告的单位是万元，且亏损区间两个端点可能为倒序。
        value = max(bounds) * 10000 if None not in bounds else None
    else:
        if str(row["report_type"]) != "1":
            return None
        actual = row["f_ann_date"]
        _date(actual)
        announced = max(announced, actual)
        if announced >= signal:
            return None
        _need(announced > period, "报表先于报告期")
        value = _amount(row[FIELDS[api][-1]])
    return period, announced, value


def _history(source, aliases, signal, years, issues):
    cutoff = (_date(signal) - dt.timedelta(days=1)).strftime("%Y%m%d")
    errors = (EvidenceError, KeyError, ValueError, TypeError, OverflowError)
    history = {}
    for api, columns in FIELDS.items():
        records = {}
        for alias in aliases:
            try:
                rows = source.tushare(api, columns, ts_code=alias, start_date=years[0][:4] + "0101",
                                      end_date=cutoff)
            except errors:
                issues.append(LABELS[api] + "资料不全")
                continue
            for row in rows:
                try:
                    if not isinstance(row, dict):
                        issues.append(LABELS[api] + "返回行异常")
                        continue
                    if row.get("end_date") not in years:
                        continue
                    item = _row(api, row, aliases, signal)
                    if item:
                        period, day, value = item
                        records.setdefault(period, {}).setdefault(day, set()).add(value)
                except errors:
                    issues.append(LABELS[api] + "字段或日期待核")
        selected = {}
        for period, dates in records.items():
            day = max(dates)
            values = dates[day]
            value = next(iter(values)) if len(values) == 1 else None
            if value is None or not math.isfinite(value):
                issues.append(period[:4] + LABELS[api] + "缺数或同日冲突")
                value = None
            selected[period] = dict(disclosed=day, yuan=value)
        history[api] = selected
    return history


def _late(source, buy, issues):
    if buy[4:6] != "04":
        return False
    month_end = buy[:4] + "0430"
    try:
        calendar = source.tushare("trade_cal", ("exchange", "cal_date", "is_open"),
                                  exchange="SSE", start_date=buy, end_date=month_end)
        days = {}
        for r in calendar:
            d = r["cal_date"]
            _date(d)
            _need(r["exchange"] == "SSE" and buy <= d <= month_end and d not in days
                  and str(r["is_open"]) in ("0", "1"), "四月日历异常")
            days[d] = str(r["is_open"]) == "1"
        _need(len(days) == (_date(month_end) - _date(buy)).days + 1 and days.get(buy), "四月日历缺日")
        return sum(days.values()) <= LATE_SESSIONS
    except (EvidenceError, KeyError, ValueError, TypeError):
        issues.append("四月剩余交易日待核")
        return False


def _confirmed_reports(audits, releases, today):
    """要求同一年度、同一落款，且本轮已经查到年报的实际公开证据。"""
    opinions = {}
    for a in audits:
        period, day = a.get("end_date"), a.get("ann_date")
        if isinstance(period, str) and isinstance(day, str) and day <= today:
            opinions.setdefault(period, {}).setdefault(day, set()).add(a.get("audit_result"))
    valid = {}
    for row in releases:
        match = re.search(r"(\d{4})年?年度报告(?:全文)?$", row["title"])
        if not match:
            continue
        year = match[1]
        history = opinions.get(year + "1231", {})
        if (history and max(history) == row["date"] and history[row["date"]] == {AUDIT_OK}
                and row["date"] > year + "1231"):
            valid[year] = row
    return valid


def _loss(x):
    return x is not None and x < 0


def review_financials(source, signal, buy, observed, info, notices, events, issues, audits, releases):
    year = int(buy[:4]) - 1
    annual, previous, q3 = str(year) + "1231", str(year - 1) + "1231", str(year) + "0930"
    history = _history(source, info["aliases"], signal, (previous, q3, annual), issues)
    info["statements"] = history
    reports = _confirmed_reports(audits, releases, observed.strftime("%Y%m%d"))
    info["confirmed_reports"] = reports

    def amount(api, period):
        return history[api].get(period, {}).get("yuan")

    pending = not any(annual in history[k] for k in ("income", "balancesheet"))
    period = previous if pending else annual
    profit = amount("income", period)
    equity = amount("balancesheet", period)
    quarterly = amount("income", q3)
    q_equity = amount("balancesheet", q3)
    forecast = amount("forecast", annual) if pending else None
    if profit is None or equity is None:
        issues.append(period[:4] + "年合并财务数据不全")
    if pending and (quarterly is None or q_equity is None):
        issues.append(str(year) + "年三季报资料不全")
    if equity is not None and equity <= 0:
        notices.append((2, period[:4] + "年末归母净资产非正"))
    if pending and q_equity is not None and q_equity <= 0:
        notices.append((2, str(year) + "年三季度末归母净资产非正"))
    if _loss(forecast) and equity is not None and equity > 0 and equity + forecast <= 0:
        notices.append((2, "%d年预告较好端仍亏%.1f万元，达到上年归母净资产%.1f万元" %
                        (year, -forecast / 10000, equity / 10000)))
    estimated = _loss(forecast) or (forecast is None and _loss(quarterly))
    if pending and str(year) not in reports and estimated and _late(source, buy, issues):
        basis = "年度预告较好端仍亏损" if forecast is not None else "三季报亏损，年度预告未核实"
        msg = "%d年报临近披露期限，尚未核到年报，%s" % (year, basis)
        notices.append((2 if _loss(profit) else 1, msg + ("，上年也亏损" if _loss(profit) else "")))
    for event in events:
        if event["kind"] not in ("年度业绩预告修正", "年报延期披露"):
            continue
        report = reports.get(event.get("year"))
        if report and _superseded(event, report):
            event.update(active=0, closed_by=report["art"], history_reason="对应年报已公开且年审为标准意见")
        elif event.get("year") in (None, str(year)) and (_loss(profit) or _loss(quarterly) or _loss(forecast)):
            event.update(active=2, context="同时有亏损证据")


def _superseded(notice, report):
    if notice["date"] > report["date"]:
        return False
    old, new = notice["available_at"], report["available_at"]
    if len(old) == 8 or len(new) == 8:
        return old.replace("-", "")[:8] < new.replace("-", "")[:8]
    return dt.datetime.fromisoformat(old) < dt.datetime.fromisoformat(new)
