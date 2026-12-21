"""外部例行检查的成交复核。只读盘后快照与日线，独立保存结果，不写回持仓、总账或仓位。"""

from __future__ import annotations

import csv
import json
import os
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from qmt_native_phase0.qn_review_evidence import (
    ACCOUNT,
    DB,
    PLANS,
    POSITIONS,
    SUMMARY,
    TERMINAL,
    auction_review,
    disk_snapshot,
    number,
    observations,
    parse_intents,
    rows,
    shares,
)
from src.portfolio_ace_m import ALL_LEGS as ACTIVE

UNKNOWN = "未知"
BROKER_EXIT_SOURCE = "券商当天全部卖出成交（含手动卖出），接口核对股数一致且券商已无持仓"


class ClosingPrices:
    """一天只读一次，只保留本次检查涉及的代码。找不到当日有效交易时不借用邻日。"""

    def __init__(self, raw, codes):
        self.raw = Path(raw)
        self.codes = codes
        self.days = {}

    def __call__(self, date, code):
        if date not in self.days:
            self.days[date] = {}
            path = self.raw / "daily" / (date + ".csv")
            if path.is_file():
                with path.open(encoding="utf-8-sig", newline="") as handle:
                    for row in csv.DictReader(handle):
                        ticker = row["ts_code"]
                        if ticker not in self.codes:
                            continue
                        if row["trade_date"] != date or ticker in self.days[date]:
                            raise ValueError("日线日期错误或重复 " + date)
                        op, high, low, close, volume = (
                            number(row[k]) for k in ("open", "high", "low", "close", "vol")
                        )
                        valid = 0 < low <= min(op, close) <= max(op, close) <= high and volume > 0
                        self.days[date][ticker] = (op, close) if valid else None
        return self.days[date].get(code)


def consolidate(items, fields):
    result = {}
    for item in items:
        key = tuple(item[col] for col in fields)
        if key in result:
            raise ValueError("重复业务记录 " + "/".join(fields))
        result[key] = item
    return result


def _matches_external_exit(parts, trade, asof):
    """逐片核对。券商整票成交额在各片重复保存，不能相加。"""
    day = trade["exit_date"]
    qty = shares(trade["entry_filled_qty"])
    amount = number(trade["exit_fill_amount"])
    if not (
        parts and qty and amount and trade["entry_date"] < day <= asof
        and trade.get("execution_status") == "已平仓"
        and shares(trade["exit_filled_qty"]) == qty
        and shares(trade["exit_remaining_qty"]) == 0
        and shares(trade["exit_other_filled_qty"]) == qty
        and abs(number(trade["exit_other_fill_amount"]) - amount) <= 0.011
    ):
        return False
    seen = set()
    total_qty, total_amount = 0, 0.0
    for pos in parts:
        # 仅接受逐票同步结案后由券商全量卖出成交补记的路径，排除程序卖单补价。
        if not (
            pos.get("status") == "closed" and pos.get("sell_date") == day
            and pos.get("broker_confirmed_absent") is True
            and str(pos.get("ghost_clear_source", "")).startswith("逐票同步-")
            and pos.get("sell_price_source") == BROKER_EXIT_SOURCE
            and pos.get("order_id") and pos["order_id"] not in seen
        ):
            return False
        seen.add(pos["order_id"])
        absent = datetime.strptime(pos["broker_confirmed_absent_at"], "%Y-%m-%d %H:%M:%S")
        filled = datetime.strptime(pos["sell_price_backfilled_at"], "%Y-%m-%d %H:%M:%S")
        if absent.strftime("%Y%m%d") != day or filled < absent or filled.strftime("%Y%m%d") > asof:
            return False
        evidence = pos["sell_price_evidence"]
        ledger = pos["exit_fills_by_date"]
        n = shares(pos["entry_shares"])
        if not (
            n and set(ledger) == {day} and shares(ledger[day]["qty"]) == n
            and shares(evidence["local_applied_qty_before"]) == 0
            and shares(evidence["broker_sell_qty"]) == qty
            and abs(number(evidence["broker_sell_amount"]) - amount) <= 0.011
        ):
            return False
        value = number(ledger[day]["amount"])
        if not value or abs(number(pos["sell_price"]) * n - value) > 0.011:
            return False
        total_qty += n
        total_amount += value
    return total_qty == qty and abs(total_amount - amount) <= 0.011


def external_exits(payload, trades, intents, asof):
    """仅为只读复核提供独立的系统外卖出证据，不构造委托，不修改成交总账。"""
    if not payload:
        return {}
    positions = json.loads(payload.decode("utf-8-sig"))
    if not isinstance(positions, list) or not all(isinstance(p, dict) for p in positions):
        raise ValueError("持仓快照格式错误")
    parts = defaultdict(list)
    for pos in positions:
        parts[pos.get("buy_date"), pos.get("strategy_leg"), pos.get("ts_code")].append(pos)
    # 券商证据按股票和日期归集。同日同票有其他退出、系统成交或不确定委托时不自动归属。
    exits = Counter((t["exit_date"], t["ts_code"]) for t in trades if t["exit_date"])
    blocked = {
        (i["day"], i["code"]) for i in intents
        if i["side"] == "SELL" and (i["qty"] or i["status"] not in TERMINAL)
    }
    buys = defaultdict(list)
    for i in intents:
        if i["side"] == "BUY":
            buys[i["day"], i["leg"], i["code"]].append(i)
    result = {}
    for t in trades:
        day, leg, code = t["exit_date"], t["strategy_leg"], t["ts_code"]
        key = t["entry_date"], leg, code
        if leg not in ACTIVE + ("E",) or exits[day, code] != 1 or (day, code) in blocked:
            continue
        if not parts.get(key) or not buys[key] or any(i["status"] not in TERMINAL for i in buys[key]):
            continue
        qty = shares(t["entry_filled_qty"])
        if sum(i["qty"] for i in buys[key]) != qty:
            continue
        if abs(sum(i["amount"] for i in buys[key]) - number(t["entry_fill_amount"])) > 0.011:
            continue
        try:
            verified = _matches_external_exit(parts[key], t, asof)
        except (KeyError, TypeError, ValueError, OverflowError):
            # 可选补证缺项或无效时，沿用原始委托与成交差异告警，绝不冲减股数。
            verified = False
        if verified:
            result[key] = dict(entry=t["entry_date"], day=day, leg=leg, code=code,
                               qty=qty, amount=number(t["exit_fill_amount"]))
    return result


def close_values(account, trades, intents, price, external=()):
    """按收盘持有数量重建；三方自洽才写更正值。手工仓、部分退出等歧义全部保留原值。"""
    day = account["date"]
    record = dict(account)
    values = {"ace_market_value": 0.0, "m_market_value": 0.0, "l_market_value": 0.0}
    stocks = Counter()
    confirmed = Counter()
    problems = set()
    for i in intents:
        if i["day"] > day:
            continue
        if i["status"] not in TERMINAL:
            problems.add("委托未终态")
        confirmed[i["leg"], i["code"]] += i["qty"] * (1 if i["side"] == "BUY" else -1)
    for sale in external:
        if sale["day"] <= day:
            confirmed[sale["leg"], sale["code"]] -= sale["qty"]
    for j in trades:
        if j["entry_date"] > day or (j["exit_date"] and j["exit_date"] <= day):
            continue
        qty = shares(j["entry_filled_qty"])
        if not qty:
            continue
        code, leg = j["ts_code"], j["strategy_leg"]
        stocks[leg, code] += qty
        daily = price(day, code)
        if not daily:
            problems.add("缺当日有效日线")
            continue
        field = {"M": "m_market_value", "L": "l_market_value"}.get(leg, "ace_market_value")
        if leg not in ACTIVE + ("E", "D"):
            problems.add("存在其他策略")
        values[field] += qty * daily[1]
    if stocks != confirmed:
        problems.add("成交数量与持仓不符")
    if len({code for leg, code in stocks}) != shares(account["position_count"]):
        problems.add("账户持仓数量不符")
    if number(account["other_market_value"]) > 0:
        problems.add("存在其他市值")
    mv = round(number(account["total_asset"]) - number(account["available_cash"]), 2)
    if abs(round(sum(values.values()), 2) - mv) > 0.011:
        problems.add("总资产减现金与日线市值不符")
    original = {field: number(account.get(field) or 0) for field in values}
    deltas = {k: round(v - original[k], 2) for k, v in values.items()}
    if account.get("recorded_at"):
        stamp = account["recorded_at"]
        if stamp[:10].replace("-", "") != day or stamp[11:16] < "15:00":
            problems.add("收盘快照时间不符")
    if not problems:
        record.update({k: round(v, 2) for k, v in values.items()})
    record.update(
        original=original,
        corrected_by=({} if problems else deltas),
        review="待核对" if problems else ("已校正" if any(deltas.values()) else "一致"),
        issues=sorted(problems),
    )
    return record


def release(items):
    versions = {j["version"] for j in items if j["qty"]}
    return next(iter(versions)) if len(versions) == 1 else ("跨版本" if versions else UNKNOWN)


def trade_row(t, grouped, price, budget, asof, *, external=False):
    leg, code, day = t["strategy_leg"], t["ts_code"], t["entry_date"]
    exit_day = t["exit_date"]
    buys = grouped[day, leg, code, "BUY"]
    sells = grouped[exit_day, leg, code, "SELL"] if exit_day else []
    n = shares(t["entry_filled_qty"])
    value = number(t["entry_fill_amount"])
    issues = []
    row = dict(
        day=day,
        exit=exit_day,
        code=code,
        leg=leg,
        name=t["name"],
        qty=n,
        amount=value,
        buy_release=release(buys),
        sell_release="系统外卖出" if external else release(sells),
        external_exit=external,
        issues=issues,
        closed=False,
        target=None,
        completion=None,
        buy_edge=None,
        sell_edge=None,
        price_edge=None,
    )
    if not n or not value:
        issues.append("无买入成交")
        return row
    for side, orders, q, gross in [
        ("买", buys, n, value),
        ("卖", sells, shares(t["exit_filled_qty"]), number(t["exit_fill_amount"])),
    ]:
        if side == "卖" and external:
            continue  # 该笔已与券商成交和逐片持仓独立核对，不要求程序卖单。
        if sum(i["qty"] for i in orders) != q or abs(sum(i["amount"] for i in orders) - gross) > 0.011:
            issues.append(side + "方委托与成交不一致")
        if any(i["status"] not in TERMINAL for i in orders):
            issues.append(side + "方委托待确认")
    frozen = t["entry_plan_source"] == "LIVE_FROZEN"
    if frozen and budget:
        target = number(budget["entry_target_amount"])
        if target and abs(target - number(t["entry_target_amount"])) <= 0.011:
            row.update(target=target, completion=value / target, amount_delta=round(value - target, 4))
            if budget.get("entry_target_qty"):
                planned = shares(budget["entry_target_qty"])
                row.update(target_qty=planned, quantity_delta=n - planned)
                if shares(t["entry_target_qty"]) != planned:
                    issues.append("冻结计划股数不符")
                if any(t[k] != budget[k] for k in ("entry_date", "strategy_leg", "ts_code")):
                    issues.append("冻结计划标的不符")
                for stage in ("auction", "pov"):
                    key = stage + "_planned_qty"
                    if shares(t[key]) != shares(budget[key]):
                        issues.append("分片计划不符")
                    row[key] = shares(budget[key])
                    row[stage + "_filled_qty"] = shares(t[stage + "_filled_qty"])
                if row["auction_filled_qty"] + row["pov_filled_qty"] + shares(t["other_buy_filled_qty"]) != n:
                    issues.append("分片与买入总数不符")
        else:
            issues.append("预算不一致")
    elif frozen:
        issues.append("缺冻结计划")
    row["target_source"] = t["entry_plan_source"]
    daily = price(day, code)
    if daily:
        op = daily[0]
        row.update(open=op, vwap=value / n, buy_edge=round(n * op - value, 4))
        if number(t.get("benchmark_open") or 0) and abs(float(t["benchmark_open"]) - op) > 0.005:
            issues.append("开盘基准不一致")
    else:
        issues.append("缺开盘基准")
    if exit_day:
        if not day < exit_day <= asof or n != shares(t["exit_filled_qty"]):
            issues.append("平仓日期或数量不符")
            return row
        out = price(exit_day, code)
        if out is None:
            issues.append("缺退出日日线")
            return row
        # 台账已按成交当时的止盈规则冻结基准。另列收盘差，不把止盈和收盘混为一谈。
        benchmark = number(t["benchmark_close"] or 0)
        sell = number(t["exit_fill_amount"])
        if not benchmark or not sell:
            issues.append("缺卖出基准或成交额")
            return row
        row.update(
            closed=True,
            sell_reference=benchmark,
            close=out[1],
            sell_vwap=sell / n,
            gross=round(sell - value, 4),
            sell_edge=None if external else round(sell - n * benchmark, 4),
            close_edge=round(sell - n * out[1], 4),
            date_match=(exit_day == t["planned_exit_date"]),
        )
        if not issues and not external:
            row["price_edge"] = round(row["buy_edge"] + row["sell_edge"], 4)
    elif shares(t["exit_filled_qty"]):
        issues.append("部分退出待核对")
    return row


def by_version(records):
    groups = defaultdict(list)
    for row in records:
        groups[row["buy_release"], row["leg"]].append(row)
    result = []
    for (version, leg), part in sorted(groups.items()):
        usable = [r for r in part if not r["issues"]]
        planned = [r for r in usable if r["target"]]
        settled = [r for r in usable if r["price_edge"] is not None]
        same = [r for r in settled if r["sell_release"] == version and version not in (UNKNOWN, "跨版本")]
        result.append(
            dict(
                version=version,
                leg=leg,
                entries=len(part),
                unresolved=len(part) - len(usable),
                frozen=len(planned),
                completion=(sum(r["amount"] for r in planned) / sum(r["target"] for r in planned))
                if planned
                else None,
                closed=len(settled),
                external_closed=sum(bool(r.get("external_exit")) for r in usable),
                same_release_closed=len(same),
                same_release_edge=round(sum(r["price_edge"] for r in same), 4) if same else None,
                buy_edge=round(sum(r["buy_edge"] for r in usable), 4) if usable else None,
            )
        )
    return result


def review(day, files, history, cash, raw, buffer):
    if not all(k in files for k in (DB, SUMMARY, ACCOUNT)):
        raise ValueError("缺盘后意图、成交或账户记录")
    intents = parse_intents(files[DB], day, history)
    positions = rows(files[SUMMARY])
    plans = consolidate(rows(files.get(PLANS, b"")), ["trade_key"])
    consolidate(positions, ["trade_key"])
    keys = consolidate(positions, ["entry_date", "strategy_leg", "ts_code"])
    accounts = consolidate(rows(files[ACCOUNT]), ["date"])
    dates = (
        [day]
        + [key[0] for key in accounts]
        + [t[k] for t in positions for k in ("entry_date", "exit_date") if t[k]]
    )
    if any(not re.fullmatch("[0-9]{8}", x) for x in dates):
        raise ValueError("无效的快照业务日期")
    if (day,) not in accounts:
        raise ValueError("无当日收盘账户记录")
    if any(d[0] > day for d in accounts):
        raise ValueError("账户快照含未来日期")
    if any(t["entry_date"] > day or t["exit_date"] > day for t in positions):
        raise ValueError("不得用后来的成交重构较早的快照")
    price = ClosingPrices(raw, {t["ts_code"] for t in positions})
    grouped = defaultdict(list)
    for i in intents:
        grouped[i["day"], i["leg"], i["code"], i["side"]].append(i)
    verified = external_exits(files.get(POSITIONS), positions, intents, day)
    trades = [
        trade_row(t, grouped, price, plans.get((t["trade_key"],)), day,
                  external=(t["entry_date"], t["strategy_leg"], t["ts_code"]) in verified)
        for t in positions
        if t["strategy_leg"] in ACTIVE
    ]
    missing = []
    for (date, leg, code, side), group in list(grouped.items()):
        if leg not in ACTIVE or not group:
            continue
        if side == "BUY" and (date, leg, code) not in keys:
            state = "有成交未入账" if any(i["qty"] for i in group) else "无成交"
            if any(i["status"] not in TERMINAL for i in group):
                state = "待确认"
            missing.append(dict(day=date, leg=leg, code=code, reason=state, release=group[0]["version"]))
        if (
            side == "SELL"
            and any(i["qty"] for i in group)
            and not any(
                t["exit_date"] == date and t["ts_code"] == code and t["strategy_leg"] == leg
                for t in positions
            )
        ):
            missing.append(
                dict(day=date, leg=leg, code=code, reason="卖出未匹配", release=group[0]["version"])
            )
    for t in plans.values():
        key = t["entry_date"], t["strategy_leg"], t["ts_code"]
        if key[1] in ACTIVE and key[0] <= day and key not in keys and not grouped[(*key, "BUY")]:
            missing.append(
                dict(day=key[0], leg=key[1], code=key[2], reason="计划无意图记录", release=UNKNOWN)
            )
    checks = [close_values(accounts[d], positions, intents, price, verified.values()) for d in sorted(accounts)]
    return dict(
        asof=day,
        trades=trades,
        versions=by_version(trades),
        account=checks,
        missing=missing,
        auction=auction_review(intents, cash, buffer),
        orders=[i for i in intents if i["leg"] in ACTIVE],
        legacy_orders=[i for i in intents if i["leg"] == "E"],
        external_exits=list(verified.values()),
    )


def save_review(result, out):
    """每个交易日一份独立归档，最后更新 latest，避免旧结果被误认成当天。"""
    out.mkdir(exist_ok=True, parents=True)
    content = json.dumps(result, ensure_ascii=False, allow_nan=False, indent=1)
    for name in (result["asof"], "latest"):
        path = out / ("execution_review_" + name + ".json")
        tmp = path.with_suffix(".tmp")
        tmp.write_text(content, encoding="utf-8")
        os.replace(tmp, path)


def selection_review(result, triggers, start):
    """直接使用正式检查输出；只保存结构化标识，不复制含异常信息的详情。"""
    events = []
    partial = False
    for trigger in triggers or ():
        fields = trigger.key.split(":")
        if (
            len(fields) < 3
            or fields[0] != "alignment"
            or not re.fullmatch("[a-z_]+", fields[1])
            or not re.fullmatch("[0-9]{8}", fields[2])
        ):
            partial = True
            continue
        code = fields[3] if len(fields) > 3 and re.fullmatch(r"[0-9]{6}\.(?:SH|SZ|BJ)", fields[3]) else ""
        events.append(dict(day=fields[2], code=code, kind=fields[1]))
    state = "未完成" if triggers is None else ("部分可核对" if partial else "已运行")
    result["selection"] = dict(status=state, start=start, events=events, m_missing_checked=False)
    for row in result["trades"]:
        codes = [e["kind"] for e in events if e["day"] == row["day"] and e["code"] in ("", row["code"])]
        row["selection_flags"] = codes
        if not start or row["day"] < start or triggers is None:
            row["selection_review"] = "未覆盖"
        elif codes:
            row["selection_review"] = "需核对"
        else:
            row["selection_review"] = "部分可核对" if partial else "未报选股差异"


def after_close(root, base, day, config, *, alignment=None, start=""):
    _, files = disk_snapshot(base, day)
    # 仅需当日和此前各成交日的日志元数据。没有历史版本的信息归入未知。
    history, cash, _ = observations(
        root / "reports" / "qmt_native", day, cache=base / "external_checks" / "execution_meta.json"
    )
    result = review(
        day, files, history, cash, root / "data" / "raw", config["live_trade"].get("cash_buffer_amount", 1000)
    )
    selection_review(result, alignment, start)
    write_account(result, root / "data" / "live_trades" / "account_daily_verified.csv")
    save_review(result, root / "reports" / "qmt_native" / "execution_review")
    return result


def write_account(result, path):
    """向统计端提供已核对序列。原始导出始终保留，不能自洽的日期有明确状态。"""
    path.parent.mkdir(exist_ok=True, parents=True)
    tmp = path.with_suffix(".tmp")
    fields = [
        "date",
        "recorded_at",
        "total_asset",
        "available_cash",
        "ace_market_value",
        "m_market_value",
        "l_market_value",
        "other_market_value",
        "position_count",
        "review",
        "issues",
    ]
    with tmp.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fields, extrasaction="ignore")
        writer.writeheader()
        for row in result["account"]:
            writer.writerow(dict(row, issues="，".join(row["issues"])))
    os.replace(tmp, path)
