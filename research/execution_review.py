"""python -m research.execution_review --help  |  盘后逐笔回放，不连接交易终端。"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
from collections import defaultdict
from pathlib import Path

from qmt_native_phase0.qn_execution_review import (
    ACTIVE,
    observations,
    review,
    save_review,
    write_account,
)
from qmt_native_phase0.qn_review_evidence import number, shares
from research.causality.auction import Order, match, minute_rows
from src.daemon import buy_l, buy_m, common
from src.market_data_quality import OPENING_SOURCES, digest, trading_date
from src.portfolio_ace_m import ACE_HARD_MARGIN_PCT, SINGLE_STOCK_CAP_PCT


def align(trades, reference, start, end):
    """日期/策略/股票全外连接。旧仓改变选股路径时，不能把未同日开仓算作漏买损失。"""
    actual = {}
    for t in trades:
        if start <= t["day"] <= end:
            key = (t["day"], t["leg"], t["code"])
            if key in actual:
                raise ValueError("实盘重复开仓")
            actual[key] = t
    simulated = {}
    for t in reference:
        if t.get("group", "组合") != "组合" or t.get("variant", "原规则") != "原规则":
            continue
        key = (t["action_date"], t["leg"], t["code"])
        if start <= key[0] <= end and key[1] in ACTIVE:
            if key in simulated:
                raise ValueError("回放中有重复开仓，检查是否混入其他方案")
            simulated[key] = t
    rows = []
    for key in sorted(actual.keys() | simulated.keys()):
        live, sim = actual.get(key), simulated.get(key)
        if sim and bool(shares(sim["qty"])) != bool(number(sim["gross"])):
            raise ValueError("回放成交数量与金额不符")
        row = dict(
            day=key[0],
            leg=key[1],
            code=key[2],
            actual=live and live["qty"],
            simulated=shares(sim["qty"]) if sim else None,
        )
        if live:
            row["actual_budget"] = live["target"]
        if sim:
            row["simulated_budget"] = number(sim["budget"])
        if sim is None:
            row["result"] = "仅实盘"
        elif live is None:
            row["result"] = "仅回放" if row["simulated"] else "仅回放意图"
        elif not row["simulated"]:
            row["result"] = "回放未成交"
        else:
            row["result"] = "同日同股"
            if not live["issues"]:
                row["quantity_diff"] = row["actual"] - row["simulated"]
                row["price_diff"] = live["vwap"] - number(sim["gross"]) / row["simulated"]
                if live["target"] is not None:
                    row["budget_diff"] = live["target"] - number(sim["budget"])
        rows.append(row)
    return rows


def auction(t, bar, room, asset, cfg):
    """历史预算锁定，只用盘前数据生成竞价单。"""
    leg, code, budget = t["leg"], t["code"], t["target"]
    base, up = bar["base"], bar["up"]
    if leg in ("A", "C"):
        hard = min(
            budget + asset * ACE_HARD_MARGIN_PCT, max(budget, asset * SINGLE_STOCK_CAP_PCT), room,
            bar["prev_amt"] * cfg["total_liquidity_cap_pct"],
        )
        price, _, qty, _, _ = common._ac_auction_order(
            upper_limit=up,
            pre_close=base,
            target_qty=common._floor_buy_quantity_by_amount(budget, bar["prev_close"]),
            auction_cash=hard,
            reference_price=bar["prev_close"],
            signal_day_amount=bar["prev_amt"],
            live_cfg=cfg,
            pov_enabled=True,
        )
    else:
        hard = budget
        price, qty, _ = common._ml_auction_order(
            ts_code=code,
            upper_limit=up,
            pre_close=base,
            budget=budget,
            auction_cash=min(room, budget),
            quantity_fn=buy_l._l_buy_quantity if leg == "L" else buy_m._m_buy_quantity,
            live_cfg=cfg,
        )
    if not 0 <= price * qty <= min(room, hard) + 1e-5 or not 0 <= price <= up:
        raise ValueError("申报冻结额或限价越界")
    return Order(t["day"], leg, code, budget, hard, price, qty)


def dual_match(result, bars, funds, config):
    """先定同日全部竞价单，再按原基准和保守情景分别重放。两套资金路径完全独立。"""
    cfg = config["live_trade"]
    fees = config.get("live_performance_report", {})
    groups = defaultdict(list)
    for t in result["trades"]:
        groups[t["day"]].append(t)
    cash_info = {c["day"]: c for c in result["auction"]}
    records = []
    for day, group in sorted(groups.items()):
        data = funds.get(day, cash_info.get(day, {}))
        reason = ""
        if data.get("available") is None or data.get("asset") is None:
            reason = "缺盘前现金或总资产"
        if any(t["target"] is None or t["issues"] for t in group):
            reason = "缺有效冻结预算或成交未对齐"
        if any(day + "|" + t["code"] not in bars for t in group):
            reason = "分钟数据不完整"
        if any(m["day"] == day for m in result["missing"]):
            reason = "同日另有未成交计划，冻结路径不完整"
        if set(cash_info.get(day, {}).get("legs", [])) - set(ACTIVE):
            reason = "存在旧策略竞价，不能忽略其资金占用"
        if not reason and any(bars[day + "|" + t["code"]].get("auction") is None and
                              bars[day + "|" + t["code"]].get("first_row_phase") != "09:25" for t in group):
            reason = "缺独立竞价成交，同日不估算"
        if reason:
            records.extend(dict(day=day, leg=t["leg"], code=t["code"], status=reason) for t in group)
            continue
        cash, asset = number(data["available"]), number(data["asset"])
        if not 0 < cash <= asset:
            raise ValueError("盘前资金异常")
        room = max(0.0, cash - cfg.get("cash_buffer_amount", 1000))
        prepared = []
        for t in sorted(group, key=lambda item: "ACLM".index(item["leg"])):
            b = bars[day + "|" + t["code"]]
            minute_rows(b, day, t["code"])
            if abs(b["op"] - t["open"]) > 0.005 or any(
                number(b[k]) == 0 for k in ("base", "up", "prev_amt", "prev_close")
            ):
                raise ValueError("分钟开盘或盘前数据异常")
            order = auction(t, b, room, asset, cfg)
            prepared.append((t, b, order))
            room = max(0.0, room - order.frozen)
        prior = {False: [], True: []}
        for t, b, order in prepared:
            row = dict(
                day=day,
                leg=t["leg"],
                code=t["code"],
                status="OK",
                actual=t["qty"],
                actual_amount=t["amount"],
                actual_vwap=t["vwap"],
                auction_price=order.price,
                auction_qty=order.qty,
                budget=t["target"],
                funds_source="输入快照" if day in funds else "盘前日志",
            )
            for strict, prefix in ((False, "standard"), (True, "conservative")):
                f = match(
                    order,
                    b,
                    cfg,
                    cash,
                    fees.get("commission_rate", 0.0003),
                    fees.get("minimum_commission", 5.0),
                    fees.get("transfer_fee_rate", 0.00001),
                    previous=prior[strict],
                    conservative=strict,
                )
                prior[strict].extend(f["payments"])
                n, amount = f["qty"], f["gross"]
                row[prefix] = rec = dict(
                    qty=n,
                    gross=amount,
                    auction=f["auction"],
                    fragments=f["fragments"],
                    evidence=f["evidence"],
                    completion=amount / t["target"],
                )
                if n and t["closed"] and not t.get("external_exit"):
                    sim = amount / n
                    reference = t["sell_reference"]
                    rec.update(
                        quantity_edge=(t["qty"] - n) * (reference - sim),
                        buy_edge=t["qty"] * (sim - t["vwap"]),
                        sell_edge=t["sell_edge"],
                        gross_edge=t["gross"] - (n * reference - amount),
                    )
                    if (
                        abs(
                            sum(rec[k] for k in ("quantity_edge", "buy_edge", "sell_edge"))
                            - rec["gross_edge"]
                        )
                        > 0.01
                    ):
                        raise ValueError("价量分解与总价差不符")
            for strict in prior:
                if sum(v for _, v in prior[strict]) > cash + 0.01:
                    raise ValueError("合计成交成本超过可用资金")
            row["sensitive"] = row["standard"]["fragments"] != row["conservative"]["fragments"]
            records.append(row)
    return records


def export_tables(report, folder):
    tables = {
        "逐笔对账": (
            "day leg code name buy_release sell_release qty amount target completion target_qty quantity_delta auction_planned_qty auction_filled_qty pov_filled_qty open vwap buy_edge "
            "exit sell_reference sell_vwap sell_edge price_edge issues",
            "开仓日 策略 股票 名称 开仓版本 平仓版本 股数 买入额 冻结目标 金额完成率 冻结计划股数 股数偏差 竞价计划股数 竞价成交股数 补仓成交股数 开盘价 均价 买入价差贡献 平仓日 卖出基准 卖出均价 卖出价差贡献 双边价差贡献 待核对",
            "trades",
        ),
        "版本统计": (
            "version leg entries unresolved frozen completion closed external_closed same_release_closed same_release_edge buy_edge",
            "开仓版本 策略 开仓笔数 待核对 有冻结目标笔数 加权完成率 程序已平笔数 系统外已平笔数 同版本平仓笔数 同版本双边价差贡献 买入价差贡献",
            "versions",
        ),
        "竞价冻结": (
            "day legs available requested balance buffer result rejected",
            "交易日 策略 可用元 申请合计元 余量元 缓冲元 核验 被拒代码",
            "auction",
        ),
        "开仓路径": (
            "day leg code result actual simulated actual_budget simulated_budget budget_diff quantity_diff price_diff",
            "行动日 策略 代码 结果 实盘股数 回放股数 实盘预算 回放预算 预算差 股数差 实盘均价减回放",
            "alignment",
        ),
        "未匹配记录": ("day leg code reason release", "日期 策略 代码 原因 版本", "missing"),
        "委托核对": (
            "day time leg code side version price requested status qty amount reason",
            "日期 申请时间 策略 代码 方向 版本 限价 申请股数 终态 成交股数 成交额 原因分类",
            "orders",
        ),
        "旧E委托核对": (
            "day time leg code side version price requested status qty amount reason",
            "日期 申请时间 策略 代码 方向 版本 限价 申请股数 终态 成交股数 成交额 原因分类",
            "legacy_orders",
        ),
        "系统外卖出": (
            "entry day leg code qty amount",
            "买入日 卖出日 策略 代码 卖出股数 卖出金额",
            "external_exits",
        ),
        "分钟验证": (
            "day leg code status actual auction_qty standard.qty conservative.qty sensitive "
            "standard.quantity_edge standard.buy_edge standard.sell_edge standard.gross_edge conservative.gross_edge",
            "开仓日 策略 代码 核对 实际股数 模拟竞价委托股数 标准股数 保守股数 成交是否敏感 股数贡献 买入价差 卖出价差 实盘减标准毛差 实盘减保守毛差",
            "minutes",
        ),
    }
    for name, (columns, head, key) in tables.items():
        if key not in report:
            continue
        path = folder / (name + ".csv")
        with path.open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(head.split())
            for item in report[key]:
                fields = []
                for k in columns.split():
                    v = item
                    for part in k.split("."):
                        v = v.get(part) if v else None
                    if isinstance(v, list):
                        v = "、".join(v)
                    if isinstance(v, str) and v.startswith(("=", "+", "-", "@")):
                        v = "'" + v
                    fields.append(round(v, 6) if isinstance(v, float) else v)
                writer.writerow(fields)


def merge_opening(bars, batch):
    day = trading_date(batch["trade_date"])
    records = batch["records"]
    data = json.dumps(records, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
    if (batch.get("source") not in OPENING_SOURCES or batch.get("sha256") != digest(data)
            or batch.get("contract", {}).get("version") != 1):
        raise ValueError("独立竞价批次版本、来源或摘要不符")
    for code, row in records.items():
        key = day + "|" + code
        if row.get("source") != batch["source"] or row.get("trade_date") != day or row.get("ts_code") != code:
            raise ValueError("独立竞价记录来源、日期或标的不符 " + key)
        if key in bars:
            if "auction" in bars[key] and bars[key]["auction"] != row:
                raise ValueError("独立竞价记录冲突 " + key)
            bars[key]["auction"] = row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--day", required=True)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--opening-auctions", type=Path, action="append", default=[],
                        help="可重复传入盘后独立竞价归档，各文件按日期和代码匹配")
    parser.add_argument("--bars", type=Path, action="append", default=[])
    parser.add_argument("--funds", type=Path)
    parser.add_argument("--orders", type=Path)
    args = parser.parse_args()
    day = dt.datetime.strptime(args.day, "%Y%m%d").strftime("%Y%m%d")
    if args.out.resolve().is_relative_to(args.root.resolve()):
        parser.error("历史复核输出请放到同步根目录外")
    hist, cash, files = observations(args.root / "reports" / "qmt_native", day, bodies=True)

    def read(path):
        return json.loads(path.read_text(encoding="utf-8-sig"))

    config = read(args.root / "config" / "config.json")
    report = review(
        day,
        files,
        hist,
        cash,
        args.root / "data" / "raw",
        config["live_trade"].get("cash_buffer_amount", 1000),
    )
    if args.orders:
        with args.orders.open(encoding="utf-8-sig", newline="") as stream:
            start = min([r["day"] for r in report["trades"] + report["missing"]], default=day)
            report["alignment"] = align(report["trades"], csv.DictReader(stream), start, day)
    if args.bars:
        bars = {}
        for path in args.bars:
            for k, v in read(path).items():
                if k in bars and bars[k] != v:
                    raise ValueError("分钟数据冲突 " + k)
                bars[k] = v
        for path in args.opening_auctions:
            merge_opening(bars, read(path))
        report["minutes"] = dual_match(report, bars, read(args.funds) if args.funds else {}, config)
    save_review(report, args.out)
    write_account(report, args.out / "account_daily_verified.csv")
    export_tables(report, args.out)
    print(
        f"{day} 开仓 {len(report['trades'])} 笔，意图 {len(report['orders'])} 条，未匹配 {len(report['missing'])} 条"
    )
    for q in report.get("minutes", []):
        print(q["day"], q["code"], q["status"], q.get("sensitive", ""))


if __name__ == "__main__":
    main()
