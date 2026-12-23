"""第 8 步：M 的选股强弱和每个条件的规律性。比较对象是当天全部 20cm 涨停股（非 ST、上市满 60 天、日均成交≥2000 万）里次日买得到的。
选股代码直接取线上 src/strategy_m.py 的 build_m_candidates，只把各项门槛放开、一字板改成只标记，避免自己重写规则。
规律性标准与 A、C、L 相同：可计年份至少 70% 有效且至少 4 年；无条件、有条件都达到=规律，只有一项=弱。
强弱标准写死在 README.md 和 _common.verdict。
用法：python research/annual_review/check_m.py 第1步输出目录
"""
import inspect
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
import src.strategy_m as rule  # noqa: E402
import src.strategy_m_reference as reference_module  # noqa: E402
from src.ace_m_replay import UnsettledReplayOutcome, replay_outcome_as_of  # noqa: E402

base, t0 = load(folder), time.time()
END = base["end"]
file = folder / "m_board.pkl"
if not file.exists():
    source = inspect.getsource(rule.build_m_candidates)
    old = 'reject("one_word")\n            continue'
    assert source.count(old) == 1
    space = dict(vars(rule))
    space.update(RET5_MIN=-9.0, MOOD_MIN=-9.0, MOOD_MAX=9.0, N20_MAX_EXCLUSIVE=10 ** 9, FD_RATIO_MAX_EXCLUSIVE=9.0)
    exec(source.replace(old, "pass"), space)
    reference_module.build_m_candidates = space["build_m_candidates"]
    pool = reference_module.MReference(CODE / "data/raw", sort_by="ret5")
    all_days = [str(d) for d in pool.open_days()]
    rows, errors = [], {}
    for n, buy in enumerate(d for d in base["days"] if d >= "20191202"):
        signal = all_days[all_days.index(buy) - 1]
        try:
            frame, _, _ = pool._signal_candidates(signal, all_days)
        except Exception as exc:
            errors[buy] = "%s: %s" % (type(exc).__name__, exc)
            continue
        for r in frame.itertuples(index=False):
            res = replay_outcome_as_of(base["m_outcome"](str(r.ts_code), buy), buy, END)
            ret = None if res is None or isinstance(res, UnsettledReplayOutcome) else float(res[2])
            rows.append((signal, buy, r.ts_code, r.ret5, r.amount, r.fd_ratio, r.low >= r.limit_up_price - 1e-6, r.mood, r.n20_limit_up, ret))
        if n % 200 == 0:
            print("%5.0fs %s %d" % (time.time() - t0, buy, len(rows)), flush=True)
    data = pd.DataFrame(rows, columns=["signal", "buy", "code", "ret5", "amount", "fd", "one_word", "mood", "n20", "ret"])
    pickle.dump((data, errors), open(file, "wb"))
data, errors = pickle.load(open(file, "rb"))
print("算不出的买入日 %d %s" % (len(errors), list(errors.items())[:5]))
keep = (data.ret5.ge(rule.RET5_MIN) & data.mood.ge(rule.MOOD_MIN) & data.mood.lt(rule.MOOD_MAX) & ~data.one_word.astype(bool)
        & data.fd.lt(rule.FD_RATIO_MAX_EXCLUSIVE) & data.n20.lt(rule.N20_MAX_EXCLUSIVE))
again = data[keep].sort_values(["buy", "ret5", "code"], ascending=[True, False, True]).groupby("buy").code.apply(list).to_dict()
online = {d: c for d, c in base["m_candidates"].items() if d in set(data.buy) | set(again)}
diff = [d for d in sorted(set(again) | set(online)) if again.get(d, []) != online.get(d, [])]
print("自查：放开门槛后再按现行门槛筛，和线上候选不同的买入日 %d / %d %s" % (len(diff), len(online), diff[:5]))
f = data[data.ret.notna()].copy()
f["year"], f["ret"], f["one_word"] = f.buy.str[:4], f.ret.astype(float), f.one_word.astype(bool)
peer = f.groupby("buy").ret.mean()
pd.set_option("display.width", 250, "display.max_columns", 40, "display.max_rows", 200)

bought = {}
have = {(b, c): r for b, c, r in zip(f.buy, f.code, f.ret)}
for day, codes in base["m_candidates"].items():
    code = next((c for c in codes if (day, c) in have), None)
    if code and "20200101" <= day <= END:
        bought[day] = (code, have[(day, code)])
g = pd.DataFrame([(d, c, r, r - peer[d]) for d, (c, r) in sorted(bought.items())], columns=["buy", "code", "ret", "excess"])


def line(label, x):
    return {"区间": label, "笔数": len(x), "胜率%": 100 * (x.ret > 0).mean(), "平均%": 100 * x.ret.mean(), "中位%": 100 * x.ret.median(),
            "同日20cm涨停平均%": 100 * (x.ret - x.excess).mean(), "超额%": 100 * x.excess.mean(),
            "超额标准误%": 100 * x.excess.std() / math.sqrt(max(len(x), 1)), "跑赢占比%": 100 * (x.excess > 0).mean()}


rows = [line(y, x) for y, x in g.groupby(g.buy.str[:4])] + [line(n, g[g.buy.between(a, b)]) for n, a, b in SEG]
print(pd.DataFrame(rows).round(2).to_string(index=False))
n, m, p10, middle, rank, text = verdict(list(zip(g.buy, g.excess)))
print("M 判定：2026-08 起 %d 笔平均超额 %.2f%%；历史同笔数连续窗口第 10 百分位 %.2f%%、中位 %.2f%%；现在排在第 %.0f 百分位 → %s" % (
    n, 100 * m, 100 * p10, 100 * middle, 100 * rank, text))
g.to_csv(folder / "M_首选超额.csv", index=False, encoding="utf-8-sig")

f["ret"] = f.ret.clip(-.5, .5)
conds = {"涨停前5日涨幅≥16.7%": f.ret5 >= rule.RET5_MIN, "昨日涨停今日平均涨0~2%": f.mood.ge(rule.MOOD_MIN) & f.mood.lt(rule.MOOD_MAX),
         "非一字板": ~f.one_word, "封单/流通市值<5%": f.fd < rule.FD_RATIO_MAX_EXCLUSIVE, "当天20cm涨停<10只": f.n20 < rule.N20_MAX_EXCLUSIVE}


def yearly(inside, within):
    good = n = 0
    detail = {}
    for y in YEARS + ["8月起"]:
        part = (f.buy.ge("20260801") if y == "8月起" else f.year.eq(y)) & within
        a, b = f.loc[part & inside, "ret"], f.loc[part & ~inside, "ret"]
        if len(a) < 10 or len(b) < 10:
            continue
        diff_ = a.mean() - b.mean()
        detail[y] = "%+.2f(%d)" % (100 * diff_, len(a))
        if y != "8月起":
            n, good = n + 1, good + (diff_ > 0)
    return good, n, detail


ok = lambda g_, n: n >= 4 and g_ >= .7 * n
rows, every = [], pd.Series(True, index=f.index)


def test(name, inside, others):
    u, c = yearly(inside, every), yearly(inside, others)
    rows.append({"条件": name, "无条件": "%d/%d" % u[:2], "有条件": "%d/%d" % c[:2],
                 "判定": "规律" if ok(*u[:2]) and ok(*c[:2]) else "弱" if ok(*u[:2]) or ok(*c[:2]) else "不是规律",
                 **{"有条件" + y: c[2].get(y, "") for y in YEARS + ["8月起"]}, "无条件8月起": u[2].get("8月起", "")})


for name, inside in conds.items():
    rest = every.copy()
    for other, value in conds.items():
        if other != name:
            rest &= value
    test(name, inside, rest)
core = every.copy()
for value in conds.values():
    core &= value
best = f.ret5 >= f[core].groupby("buy").ret5.transform("max").reindex(f.index).fillna(99)
test("排序：前5日涨幅最高的优于其余", best, core)
print(pd.DataFrame(rows).to_string(index=False))
pd.DataFrame(rows).to_csv(folder / "M_规律性.csv", index=False, encoding="utf-8-sig")
for name, column, edges in (("前5日涨幅", "ret5", [-1, 0, .05, .1, .1671, .25, .4, 9]), ("昨日涨停今日平均涨幅", "mood", [-1, -.02, -.01, 0, .01, .02, .03, .05, 1]),
                            ("当天20cm涨停只数", "n20", [0, 3, 6, 10, 15, 25, 60, 999])):
    rest = every.copy()
    for other, value in conds.items():
        if column not in {"涨停前5日涨幅≥16.7%": "ret5", "昨日涨停今日平均涨0~2%": "mood", "当天20cm涨停<10只": "n20"}.get(other, ""):
            rest &= value
    x = f[rest]
    print("其余条件满足，按%s分档：" % name)
    print(x.groupby(pd.cut(x[column], edges, right=False), observed=True).ret.agg(["size", "mean", "median"]).assign(
        mean=lambda t: 100 * t["mean"], median=lambda t: 100 * t["median"]).round(2).to_string())
