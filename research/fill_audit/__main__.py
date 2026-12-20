"""python -m research.fill_audit --help"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path
import tempfile

from .orders import load_orders, reconcile, verify_trades, exit_comparison
from .snapshots import compare
from .history import inventory


def unique(pairs):
    obj = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"重复 JSON 键 {k}")
        obj[k] = v
    return obj


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique)


def write_table(path, rows):
    if not rows:
        return
    with path.open("x", encoding="utf-8-sig", newline="") as stream:
        out = csv.DictWriter(stream, fieldnames=list(dict.fromkeys(k for r in rows for k in r)))
        out.writeheader()
        for row in rows:
            out.writerow({k: "'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@"))
                          else v for k, v in row.items()})


def summary(details):
    result = []
    for stage in sorted({r["阶段"] for r in details}):
        rows = [r for r in details if r["阶段"] == stage]
        known = [r for r in rows if r["原多算"] is not None and r["复核多算"] is not None]
        result.append(dict(阶段=stage, 委托=len(rows), 可比=len(known), 待核验=len(rows)-len(known),
                           股票日=len({(r["日期"], r["代码"]) for r in rows}),
                           已确认有成交=sum(r["终态已知"] and r["成交股数"] > 0 for r in rows),
                           **{key:sum(r[key] for r in known) for key in ("原多算", "原漏算", "复核多算", "复核漏算")}))
    return result


def run(args):
    if bool(args.ticks) != bool(args.pairs):
        raise ValueError("快照目录和竞价对照须同时提供")
    if args.out.exists():
        raise FileExistsError("请指定全新的输出目录，保留已有核验记录")
    orders = load_orders(args.orders)
    bars = read(args.bars)
    if args.auction:
        for raw in read(args.auction):
            key = raw["trade_date"] + "|" + raw["ts_code"]
            data = bars.setdefault(key, {})
            if data.get("auction") is not None:
                raise ValueError(f"不能覆盖既有竞价 {key}")
            data["auction"] = [raw[k] for k in ("price", "vol", "amount")]
    details, totals = reconcile(orders, bars, load_orders(args.mirror) if args.mirror else None)
    if args.trades:
        with args.trades.open(encoding="utf-8-sig", newline="") as f:
            verify_trades(totals, csv.DictReader(f))
    tables = {"委托逐条核验":details, "成交按日汇总":totals, "平仓估价比较":exit_comparison(details, totals, bars),
              "分阶段误差":summary(details)}
    if args.history:
        tables["历史证据清单"] = inventory(read(args.history))
    if args.pairs:
        tables["盘口交叉校验"] = compare(args.ticks, read(args.pairs))
    files = {k:hashlib.sha256(v.read_bytes()).hexdigest() for k,v in vars(args).items()
             if isinstance(v, Path) and k != "out"}
    report = dict(版本=1, 输入摘要=files, 分阶段=tables["分阶段误差"], 原因=dict(Counter(r["证据"] for r in details)),
                  委托总数=len(details), 股票日方向=len(totals), 未终结=sum(not r["终态已知"] for r in details),
                  已比对逐笔表=bool(args.trades), 已比对委托副表=bool(args.mirror),
                  快照数=len(tables.get("盘口交叉校验", [])),
                  历史数=len(tables.get("历史证据清单", [])),
                  双项通过数=sum(i["双项通过"] for i in tables.get("历史证据清单", [])))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.out.parent) as temp:
        root = Path(temp)
        for name, rows in tables.items():
            write_table(root / (name+".csv"), rows)
        (root/"核验摘要.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False),
                                           encoding="utf-8")
        root.rename(args.out)
    return report


def main(argv=None):
    p = argparse.ArgumentParser(description="盘后只读成交核对。只读本地文件，输出到新目录。")
    p.add_argument("--orders", type=Path, required=True, help="委托核对 CSV")
    p.add_argument("--bars", type=Path, required=True, help="逐日分钟和独立竞价 JSON")
    p.add_argument("--mirror", type=Path, help="另一路委托导出 CSV")
    p.add_argument("--auction", type=Path, help="只补空缺的独立竞价 JSON")
    p.add_argument("--trades", type=Path, help="同区间的逐笔对账 CSV")
    p.add_argument("--ticks", action="append", type=Path, help="快照根目录，可重复")
    p.add_argument("--pairs", type=Path, help="快照区间独立竞价和开盘行 JSON")
    p.add_argument("--history", type=Path, help="历史行情与独立竞价 JSON，可另行统计严格覆盖率")
    p.add_argument("--out", type=Path, required=True)
    report = run(p.parse_args(argv))
    print(json.dumps(report, ensure_ascii=False))
    return report


if __name__ == "__main__":
    main()
