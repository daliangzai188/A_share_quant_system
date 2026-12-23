"""第 7 步：L 的选股强弱和每个条件的规律性。比较对象是当天龙虎榜（单日、三日榜）上全部买得到的非 ST 股票。
规律性标准与 A、C 相同：可计年份至少 70% 有效且至少 4 年；无条件、有条件都达到=规律，只有一项=弱。
强弱标准写死在 README.md 和 _common.verdict。
用法：python research/annual_review/check_l.py 第1步输出目录
"""
import math
import os
import pickle
import sys
import time
from pathlib import Path

from _common import CODE, SEG, YEARS, load, verdict
import pandas as pd

folder = Path(sys.argv[1]).resolve()
os.chdir(CODE)
import scripts.run_strategy_l_signal as sig  # noqa: E402
from src import strategy_l as rule  # noqa: E402
from src.ace_m_replay import RawPrices, UnsettledReplayOutcome, make_l_outcome, replay_outcome_as_of  # noqa: E402

assert Path(sig.__file__).resolve().is_relative_to(CODE.resolve())
base, t0 = load(folder), time.time()
END, days = base["end"], sig.open_days()
file = folder / "l_board.pkl"
if not file.exists():
    names, list_dates = sig.load_names()
    cache = sig.BarCache(130)
    outcome = make_l_outcome(RawPrices(CODE / "data/raw", cached_days=64), [d for d in days if d <= END], name_on=names.name_on,
                             list_dates=list_dates)
    signals = [d for d in days if "20191129" <= d < END]
    hist = sig.board_history([d for d in days if days[days.index(signals[0]) - 60] <= d <= END])
    rows, picked = [], {}
    for n, d in enumerate(signals):
        i = days.index(d)
        window, buy = days[i - 60:i + 1], days[i + 1]
        lhb = sig._historical_lhb(d)
        out, diag = sig.candidates_for(d, days, cache, names, list_dates, hist, lhb)
        picked[buy] = list(out.ts_code[:3]) if not out.empty else []
        board = rule.canonical_board(lhb[0]).merge(rule.seat_metrics(lhb[1]), on=["ts_code", "reason"], how="left")
        board["buy2_pct"], board["hhi_pct"] = board.buy2_share.rank(pct=True), board.buy_hhi.rank(pct=True)
        basic = sig.read_csv(sig.RAW / "daily_basic" / ("%s.csv" % d), dtype={"ts_code": str})
        share = dict(zip(basic.ts_code, basic.total_share)) if "total_share" in basic else {}
        inp = rule.LInputs(signal_date=d, days=window, bars=sig.BarsView(cache), pct_chg_mean=diag["market_mean_pct"], top_list=None,
                           top_inst=None, board_history=hist, total_share=share, list_dates=list_dates, name_on=names.name_on)
        today = cache.day(d)
        for r in board.itertuples(index=False):
            code, bar = str(r.ts_code), today.get(str(r.ts_code))
            name = names.name_on(code, d) or str(r.name)
            listed = rule.listing_day_number(list_dates.get(code, ""), d, days)
            if (not rule._valid(bar) or rule.is_st_name(name) or rule.is_unreformed_name(name) or "风险警示" in name
                    or rule.below_face_value(bar["close"]) or listed is None or listed < rule.MIN_LISTING_DAY):
                continue
            pre = rule._p2(bar["pre_close"])
            amp = (rule._p2(bar["high"]) - rule._p2(bar["low"])) / pre if pre > 0 else math.nan
            res = replay_outcome_as_of(outcome(code, buy), buy, END)
            if res is None or isinstance(res, UnsettledReplayOutcome):
                ret = None
            else:
                ret = res[2]
            count = board_days = tm = math.nan
            if amp >= rule.AMPLITUDE_MIN:
                count = sum(rule._closed_limit_up(code, x, inp) for x in window[1:])
                board_days = sum(code in hist.get(x, ()) for x in window[:-1])
                amts = [float(b["amount"]) for b in (cache.day(x).get(code) for x in window[-21:-1]) if b and b.get("amount") == b.get("amount")]
                tm = float(bar["amount"]) / (sum(amts) / 20) if len(amts) == 20 and sum(amts) > 0 else math.inf
            rows.append((d, buy, code, diag["branch"], diag["market_mean_pct"], amp, float(r.l_amount), r.buy2_pct, r.hhi_pct, r.named_sell,
                         share.get(code, math.nan), count, board_days, tm, ret))
        if n % 200 == 0:
            print("%5.0fs %s %d" % (time.time() - t0, d, len(rows)), flush=True)
    data = pd.DataFrame(rows, columns=["d", "buy", "code", "branch", "mean", "amp", "l_amount", "buy2_pct", "hhi_pct", "named_sell", "share",
                                       "count60", "board60", "tm", "ret"])
    pickle.dump((data, picked), open(file, "wb"))
data, picked = pickle.load(open(file, "rb"))
same = [d for d in picked if d in base["l_picks"] and picked[d][:1] != base["l_picks"][d][:1]]
print("重算首选与线上缓存不同的买入日：%d / %d %s" % (len(same), len(picked), [(d, picked[d][:1], base["l_picks"][d][:1]) for d in same[:12]]))
f = data[data.ret.notna()].copy()
f["year"], f["ret"] = f.buy.str[:4], f.ret.astype(float)
peer = f.groupby("buy").ret.mean()
pd.set_option("display.width", 250, "display.max_columns", 40, "display.max_rows", 200)

# ---------- 首选的超额 ----------
first = [(d, codes[0]) for d, codes in base["l_picks"].items() if codes and "20200101" <= d <= END]
g = pd.DataFrame(first, columns=["buy", "code"]).merge(f[["buy", "code", "ret", "branch"]], on=["buy", "code"], how="inner")
g["excess"] = g.ret - g.buy.map(peer)
g = g.sort_values("buy")


def line(label, x):
    return {"区间": label, "笔数": len(x), "胜率%": 100 * (x.ret > 0).mean(), "平均%": 100 * x.ret.mean(), "中位%": 100 * x.ret.median(),
            "同日上榜平均%": 100 * (x.ret - x.excess).mean(), "超额%": 100 * x.excess.mean(), "超额标准误%": 100 * x.excess.std() / math.sqrt(max(len(x), 1)),
            "跑赢占比%": 100 * (x.excess > 0).mean()}


rows = [line(y, x) for y, x in g.groupby(g.buy.str[:4])] + [line(n, g[g.buy.between(a, b)]) for n, a, b in SEG]
rows += [line("分支一（市场不弱）", g[g.branch.eq(1)]), line("分支二（市场偏弱）", g[g.branch.eq(2)])]
print(pd.DataFrame(rows).round(2).to_string(index=False))
n, m, p10, middle, rank, text = verdict(list(zip(g.buy, g.excess)))
print("L 判定：2026-08 起 %d 笔平均超额 %.2f%%；历史同笔数连续窗口第 10 百分位 %.2f%%、中位 %.2f%%；现在排在第 %.0f 百分位 → %s" % (
    n, 100 * m, 100 * p10, 100 * middle, 100 * rank, text))
g.to_csv(folder / "L_首选超额.csv", index=False, encoding="utf-8-sig")

# ---------- 条件规律性 ----------
f["ret"] = f.ret.clip(-.5, .5)
amp = f.amp >= rule.AMPLITUDE_MIN
b1, b2 = f.branch.eq(1), f.branch.eq(2)
la, bp = f.l_amount <= rule.B1_L_AMOUNT_MAX, f.buy2_pct <= rule.B1_BUY2_PCT_MAX
ns, ts, hp = f.named_sell >= rule.B2_NAMED_SELL_MIN, f["share"] <= rule.B2_TOTAL_SHARE_MAX, f.hhi_pct >= rule.B2_HHI_PCT_MIN


def yearly(inside, within):
    good = n = 0
    detail = {}
    for y in YEARS + ["8月起"]:
        part = (f.buy.ge("20260801") if y == "8月起" else f.year.eq(y)) & within
        a, b = f.loc[part & inside, "ret"], f.loc[part & ~inside, "ret"]
        if len(a) < 10 or len(b) < 10:
            continue
        diff = a.mean() - b.mean()
        detail[y] = "%+.2f(%d)" % (100 * diff, len(a))
        if y != "8月起":
            n, good = n + 1, good + (diff > 0)
    return good, n, detail


ok = lambda g_, n: n >= 4 and g_ >= .7 * n
rows = []


def test(name, inside, scope, others):
    u, c = yearly(inside, scope), yearly(inside, scope & others)
    rows.append({"条件": name, "无条件": "%d/%d" % u[:2], "有条件": "%d/%d" % c[:2],
                 "判定": "规律" if ok(*u[:2]) and ok(*c[:2]) else "弱" if ok(*u[:2]) or ok(*c[:2]) else "不是规律",
                 **{"有条件" + y: c[2].get(y, "") for y in YEARS + ["8月起"]}, "无条件8月起": u[2].get("8月起", "")})


every = pd.Series(True, index=f.index)
test("振幅≥20.117%（分支一）", amp, b1, la & bp)
test("振幅≥20.117%（分支二）", amp, b2, ns & ts & hp)
test("分支一 龙虎榜成交额≤10亿", la, b1, amp & bp)
test("分支一 买入前两名占比分位≤0.91", bp, b1, amp & la)
test("分支二 卖方普通营业部≥3家", ns, b2, amp & ts & hp)
test("分支二 总股本≤8.32亿股", ts, b2, amp & ns & hp)
test("分支二 买入集中度分位≥0.28", hp, b2, amp & ns & ts)
core1, core2 = b1 & amp & la & bp, b2 & amp & ns & ts & hp
top1 = f.count60 >= f[core1].groupby("buy").count60.transform("max").reindex(f.index).fillna(-1)
test("分支一 排序：60日涨停次数最多的优于其余", top1, core1, every)
top2 = f.board60 >= f[core2].groupby("buy").board60.transform("max").reindex(f.index).fillna(-1)
test("分支二 排序：60日上榜天数最多的优于其余", top2, core2, every)
print(pd.DataFrame(rows).to_string(index=False))
pd.DataFrame(rows).to_csv(folder / "L_规律性.csv", index=False, encoding="utf-8-sig")
bins = pd.cut(f[b1 & la & bp].amp, [0, .05, .1, .15, .2, .25, .3, 1])
print("分支一（其余条件满足）按振幅分档：")
x = f[b1 & la & bp]
print(x.groupby(bins, observed=True).ret.agg(["size", "mean", "median"]).assign(mean=lambda t: 100 * t["mean"], median=lambda t: 100 * t["median"]).round(2).to_string())
x = f[b2 & ns & ts & hp]
print("分支二（其余条件满足）按振幅分档：")
print(x.groupby(pd.cut(x.amp, [0, .05, .1, .15, .2, .25, .3, 1]), observed=True).ret.agg(["size", "mean", "median"]).assign(
    mean=lambda t: 100 * t["mean"], median=lambda t: 100 * t["median"]).round(2).to_string())
