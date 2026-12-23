"""第 4 步：A、C 的选股是不是变弱（标准写死在 README.md 和 _common.verdict）。
用法：python research/annual_review/strength_ac.py 第1步输出目录
"""
import sys
import numpy as np
import pandas as pd
from _common import SEG, load, replay, verdict

folder = sys.argv[1]
base = load(folder)
pool = pd.read_pickle(folder + "/pool_outcomes.pkl")
pool["st"] = pool.is_st.astype(str).str.lower().isin(["true", "1", "1.0"])
mean = {(h, st): pool[pool["status%d" % h].eq("OK") & (~pool.st if st else True)].groupby("trade_date")["ret%d" % h].mean()
        for h in (2, 3) for st in (False, True)}
truthy = lambda s: s.astype(str).str.lower().isin(["true", "1", "1.0"])
trades = replay(base)[1]
opened = {leg: set(zip(trades[trades.leg.eq(leg)].action_date, trades[trades.leg.eq(leg)].ts_code)) for leg in "AC"}
pd.set_option("display.width", 220, "display.max_columns", 30)


def line(label, g):
    ex = g.excess
    se = ex.std(ddof=1) / np.sqrt(len(ex)) if len(ex) > 1 else np.nan
    return {"区间": label, "笔数": len(g), "胜率%": 100 * (g.r > 0).mean(), "平均%": 100 * g.r.mean(), "中位%": 100 * g.r.median(),
            "同日涨停平均%": 100 * g.peer.mean(), "超额%": 100 * ex.mean(), "超额中位%": 100 * ex.median(),
            "超额标准误%": 100 * se, "跑赢占比%": 100 * (ex > 0).mean(), "非ST对照超额%": 100 * g.excess2.mean()}


for leg in "AC":
    p = base["legs"][leg].copy()
    p["r"] = pd.to_numeric(p.stock_return_before_fees, errors="coerce")
    p = p[truthy(p.position_opened) & truthy(p.outcome_observable) & p.status.astype(str).eq("OK") & p.r.notna()]
    p["hold"] = pd.to_numeric(p.hold_offset).astype(int)
    p["sig"] = p.signal_date.astype(str)
    p["peer"] = [mean[(h, False)].get(d, np.nan) for h, d in zip(p.hold, p.sig)]
    p["peer2"] = [mean[(h, True)].get(d, np.nan) for h, d in zip(p.hold, p.sig)]
    p["excess"], p["excess2"] = p.r - p.peer, p.r - p.peer2
    # 自查：第一名自己的收益和研究池同一只票的收益要一致
    own = p.merge(pool[["trade_date", "ts_code", "ret2", "ret3"]], left_on=["sig", "ts_code"], right_on=["trade_date", "ts_code"], how="left")
    gap = np.nanmax(abs(np.where(own.hold.eq(2), own.ret2, own.ret3) - own.r))
    p = p[p.sig >= "20200101"].sort_values("sig")
    print("\n==== %s：可买的第一名 %d 笔（缺对照 %d），和研究池同票收益最大差 %.2g" % (leg, len(p), p.peer.isna().sum(), gap))
    rows = [line(str(y), g) for y, g in p.groupby(p.sig.str[:4])] + [line(n, p[p.sig.between(a, b)]) for n, a, b in SEG]
    traded = p[[k in opened[leg] for k in zip(p.action_date.astype(str), p.ts_code)]]
    rows += [line("（对照）组合里实际开的 8月起", traded[traded.sig >= "20260801"]), line("（对照）组合里实际开的 全部", traded)]
    if leg == "C":
        rows += [line("分支：" + str(b)[-24:], g) for b, g in p.groupby(p.matched_strategy_branch_ids.astype(str))]
    print(pd.DataFrame(rows).round(2).to_string(index=False))
    n, m, p10, middle, rank, text = verdict(list(zip(p.sig, p.excess)))
    print("判定：2026-08 起 %d 笔平均超额 %.2f%%；历史同笔数连续窗口第 10 百分位 %.2f%%、中位 %.2f%%；现在排在第 %.0f 百分位 → %s" % (
        n, 100 * m, 100 * p10, 100 * middle, 100 * rank, text))
    p.to_csv("%s/%s_第一名超额.csv" % (folder, leg), index=False, encoding="utf-8-sig")
