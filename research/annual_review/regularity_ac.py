"""第 6 步：A、C 每个入选/排除/排序条件是不是规律（标准沿用 research/annual_review_ablation/audit_ace.py 写死的）。
- 某年“有效”：满足条件的样本不少于 10 只，且均值高于不满足的（排除类条件则是被排除的那档更差）；
- 无条件：在全部买得到的涨停股里看；有条件：这条腿其余条件都满足的股票里看；
- 两项都达到“可计年份至少 70% 有效、且至少 4 年”=规律；只有一项=弱；都没有=不是规律（或样本不够）。
收益口径：T+1 开盘买，A 和 C 扩展分支 T+2 收盘卖，C 其余分支 T+3 收盘卖；买不到的不算；单笔截在 ±50%。
条件清单按 2026-12-23 的现行规则写，规则改过先改清单。
用法：python research/annual_review/regularity_ac.py 第1步输出目录      （需要先跑第 3 步）
"""
import sys
import numpy as np
import pandas as pd
from _common import YEARS

folder = sys.argv[1]
raw = pd.read_pickle(folder + "/pool_outcomes.pkl")
raw = raw[raw.trade_date >= "20200101"].copy()
raw["year"] = raw.trade_date.str[:4]
raw["st"] = raw.is_st.astype(str).str.lower().isin(["true", "1", "1.0"])
raw = raw[~raw.st]   # A、C 都不买 ST，规律性只在能选的股票里看


def frame(hold):
    f = raw[raw["status%d" % hold].eq("OK")].copy()
    f["ret"] = f["ret%d" % hold].clip(-.5, .5)
    return f


f2, f3 = frame(2), frame(3)


def mask(f, conds):
    m = pd.Series(True, index=f.index)
    for col, vals in conds:
        m &= f[col].astype(str).isin([str(v) for v in vals])
    return m


def yearly(f, inside, within, exclude):
    good = n = 0
    detail = {}
    for y in YEARS:
        part = f.year.eq(y) & within
        a, b = f.loc[part & inside, "ret"], f.loc[part & ~inside, "ret"]
        if len(a) < 10 or len(b) < 10:
            continue
        d = a.mean() - b.mean()
        detail[y] = "%+.2f(%d)" % (100 * d, len(a))
        n += 1
        good += (d < 0) if exclude else (d > 0)
    late = f.trade_date.ge("20260801") & within
    a, b = f.loc[late & inside, "ret"], f.loc[late & ~inside, "ret"]
    detail["8月起"] = "%+.2f(%d)" % (100 * (a.mean() - b.mean()), len(a)) if len(a) >= 5 and len(b) >= 5 else "样本%d" % len(a)
    return good, n, detail


ok = lambda g, n: n >= 4 and g >= .7 * n
rows = []


def test(leg, name, f, cond, others, exclude=False, inside=None):
    inside = mask(f, [cond]) if inside is None else inside
    u = yearly(f, inside, pd.Series(True, index=f.index), exclude)
    c = yearly(f, inside, mask(f, others), exclude)
    verdict = "规律" if ok(*u[:2]) and ok(*c[:2]) else "弱" if ok(*u[:2]) or ok(*c[:2]) else "不是规律"
    rows.append({"腿": leg, "条件": name, "方向": "排除" if exclude else "入选", "无条件": "%d/%d" % u[:2], "有条件": "%d/%d" % c[:2],
                 "判定": verdict, **{"有条件" + y: c[2].get(y, "") for y in YEARS + ["8月起"]}, "无条件8月起": u[2]["8月起"]})


FD = ["0_1pct_0_3pct", "0_3pct_0_5pct", "0_5pct_1pct"]
A = [("segment_limit_up_count_bucket", ["lt_5"]), ("market_chain_count_bucket", ["8_15"]), ("fd_ratio_bucket", FD)]
names = ["分段涨停<5只", "全市场连板8~15只", "封单0.1%~1%"]
for i, cond in enumerate(A):
    test("A", names[i], f2, cond, A[:i] + A[i + 1:])
test("A", "连板≥15只（过热）", f2, ("market_chain_count_bucket", ["15_30", "gte_30"]), [A[0], A[2]], True)
test("A", "连板<8只（过冷）", f2, ("market_chain_count_bucket", ["lt_3", "3_8"]), [A[0], A[2]], True)
for b in FD:
    test("A", "封单细分 " + b, f2, ("fd_ratio_bucket", [b]), A)
test("A", "补位：封单1%~2%非一字", f2, None, A[:2], inside=mask(f2, [("fd_ratio_bucket", ["1pct_2pct"])]) & ~f2.board_type.eq("one_word"))
test("A", "成交额倍率0.8~1.2", f2, ("amount_ratio_bucket", ["0_8_1_2"]), A, True)
test("A", "科创板", f2, ("market_segment", ["star"]), A, True)
test("A", "北交所且前日涨0~3%", f2, None, A, True, inside=mask(f2, [("market_segment", ["bj"]), ("prev_pct_chg_bucket", ["0_3"])]))
test("A", "下午首次封板", f2, ("first_time_bucket", ["afternoon"]), A, True)
for col, val, sign in (("retreat_state_bucket", "neutral", 1), ("market_limit_down_count_bucket", "5_15", 1), ("limit_up_count_bucket", "50_80", 1),
                       ("first_time_detail_bucket", "1100_1330", 1), ("amount_ratio_bucket", "gte_5", -1), ("turnover_rate_bucket", "6_10", -1)):
    test("A", "排序%s：%s=%s" % ("加分" if sign > 0 else "减分", col, val), f2, (col, [val]), A, sign < 0)
high = f2.limit_times.astype(float) >= 2
test("A", "排序：连板高度≥2板优于首板", f2, None, A, inside=high)

C1 = [("market_chain_count_bucket", ["15_30"]), ("segment_limit_up_count_bucket", ["40_80"]),
      ("first_time_detail_bucket", ["1100_1330"]), ("board_type", ["multi_open"])]
C2 = [("limit_up_count_bucket", ["50_80"]), ("market_leader_rank_bucket", ["rank_4_10"]), ("fd_ratio_bucket", ["0_1pct_0_3pct"])]
C22 = [("limit_up_count_bucket", ["50_80"]), ("market_leader_rank_bucket", ["rank_2_3"]), ("fd_ratio_bucket", ["0_1pct_0_3pct"]),
       ("market_limit_down_count_bucket", ["lt_5", "5_15", "15_30"])]
C3 = [("limit_up_count_bucket", ["30_50"]), ("market_leader_rank_bucket", ["rank_4_10"]), ("fd_ratio_bucket", ["0_1pct_0_3pct"]),
      ("market_chain_count_bucket", ["lt_3", "3_8", "8_15", "gte_30"]), ("amount_ratio_bucket", ["lt_0_8", "0_8_1_2", "1_2_2", "3_5", "gte_5"])]
for label, conds, f in (("核心承接", C1, f3), ("强势龙头4~10名", C2, f3), ("强势龙头2~3名", C22, f3), ("30~50只扩展", C3, f2)):
    for i, cond in enumerate(conds):
        test("C", "%s %s=%s" % (label, cond[0], "/".join(cond[1])[:24]), f, cond, conds[:i] + conds[i + 1:])
anyc = mask(f3, C1) | mask(f3, C2) | mask(f3, C22)
t, o = f3.limit_times.astype(float), f3.open_times.astype(float)
bad = (t.eq(2) & o.ge(4)) | (t.isin([3, 4]) & o.ge(11)) | (t.ge(5) & o.ge(4))
f3["_in_c"] = np.where(anyc, "y", "n")
test("C", "风险：按板高炸板过多", f3, None, [("_in_c", ["y"])], True, inside=bad)
test("C", "风险：炸板恰好1次", f3, None, [("_in_c", ["y"])], True, inside=o.eq(1))
table = pd.DataFrame(rows)
pd.set_option("display.width", 330, "display.max_columns", 40, "display.max_rows", 200, "display.max_colwidth", 60)
print(table.to_string(index=False))
table.to_csv(folder + "/规律性.csv", index=False, encoding="utf-8-sig")
print("\n各年可买涨停股数与平均收益（T+2 / T+3）：")
print(pd.DataFrame({"T+2只数": f2.groupby("year").size(), "T+2平均%": 100 * f2.groupby("year").ret.mean(),
                    "T+3平均%": 100 * f3.groupby("year").ret.mean()}).round(2).to_string())
