"""第 5 步：A、C 现行每个条件逐个去掉（其余不动），看这条腿单独账户逐年收益、单笔中位数和整个 ACE+M+L。
判定标准沿用 research/annual_review_ablation/analyze.py 写死的：去掉后至少 5 年变差=有用；最多 2 年变差=拟合嫌疑；其余=不确定。
每个方案都重算影子账和停手判定，再做组合回放。只用来找问题，不挑方案。
条件清单按 2026-12-23 的现行规则写，规则改过先改清单。
用法：python research/annual_review/drop_one_ac.py 第1步输出目录
"""
import copy
import multiprocessing
import os
import pickle
import sys
import time
from pathlib import Path

from _common import CODE, SPANS, YEARS, load, market_nav, replay, span_stats
import pandas as pd

folder = Path(sys.argv[1]).resolve()
os.chdir(CODE)
from src.ace_m_replay import ace_plans_by_day  # noqa: E402
from src.acde_plan import build_variant_plan, execution_kwargs, load_monthly_config, plan_context, variant_sets  # noqa: E402
from src.acde_rolling_candidates import StaticOutcomeCache, VariantDefinition, _profiles_from_axes  # noqa: E402
from src.acde_rolling_framework import FIXED_PRIORITY, ResearchWindow, replay_action_date_cash_portfolio  # noqa: E402
from src.c_risk_history import replay_risks  # noqa: E402
from src.a_turnover import replay_turnover  # noqa: E402
from src.equity_curve_stop import ace_confirmed_flags, shadow_nav_from_detail  # noqa: E402
from src.utils.config import load_json_config  # noqa: E402

t0 = time.time()
base = load(folder)
END = base["end"]
raw = CODE / "data/raw"
config = load_json_config(CODE / "config/config.json")
monthly = load_monthly_config(CODE / "config/acde_rolling_optimization.json")
context = plan_context(window=ResearchWindow("ABLATION", str(base["nav"].index[0]), END, "shadow", False),
                       feature_path=folder / "dataset/strict_feature_pool.csv", sentiment_path=folder / "dataset/market_sentiment.csv",
                       calendar_path=raw / "trade_calendar.csv",
                       minimum_limit_up_count=int(monthly["market_controller"]["minimum_limit_up_count"]))
baselines, _ = variant_sets()
cache, execution, POOL = StaticOutcomeCache(), execution_kwargs(monthly), context["signal_pool"]
c_known, turnover = replay_risks(config, CODE), replay_turnover(config, raw, base["open_days"])


def plan(leg, payload):
    return build_variant_plan(VariantDefinition(leg, "X", "X", payload, 1, True, "逐个去掉"), signal_pool=POOL, cutoff=END, outcome_cache=cache)


def shadow(legs):
    detail = replay_action_date_cash_portfolio({k: legs.get(k, pd.DataFrame()) for k in ("A", "C")}, action_dates=context["action_dates"],
                                               priority=FIXED_PRIORITY, **execution)
    return shadow_nav_from_detail(detail, context["action_dates"], initial_cash=float(execution["initial_cash"])), detail


# ---------- A ----------
A0 = baselines["A"].payload
SEG = ["lt_5", "5_10", "10_20", "20_40", "40_80", "gte_80"]
CHAIN = ["lt_3", "3_8", "8_15", "15_30", "gte_30"]
FD = ["lt_0_1pct", "0_1pct_0_3pct", "0_3pct_0_5pct", "0_5pct_1pct", "1pct_2pct", "2pct_5pct", "gte_5pct"]


def a_axes(segments=("lt_5",), chains=("8_15",), fds=("0_5pct_1pct", "0_3pct_0_5pct", "0_1pct_0_3pct")):
    c = copy.deepcopy(A0)
    c["candidate_filters"]["condition_profiles"] = _profiles_from_axes(prefix="ABL", segment_values=list(segments),
                                                                       chain_values=list(chains), fd_values=list(fds))
    return c


def edit(payload, fn):
    c = copy.deepcopy(payload)
    fn(c)
    return c


def drop_exclude(column):
    def fn(c):
        c["candidate_filters"]["exclude_conditions"] = [x for x in c["candidate_filters"]["exclude_conditions"] if str(x.get("column")) != column]
        if column == "market_segment":
            c["universe"]["exclude_market_segments"] = [s for s in c["universe"].get("exclude_market_segments", []) if s != "star"]
    return fn


def drop_score(name):
    def fn(c):
        c["ranking"]["score_rules"] = [r for r in c["ranking"]["score_rules"] if r["column"] != name]
    return fn


VARIANTS = {
    "A-分段热度（冷门分段）": ("A", a_axes(segments=SEG)),
    "A-连板环境（整条）": ("A", a_axes(chains=CHAIN)),
    "A-连板下限（≥8）": ("A", a_axes(chains=["lt_3", "3_8", "8_15"])),
    "A-连板上限（<15）": ("A", a_axes(chains=["8_15", "15_30", "gte_30"])),
    "A-封单条件（整条）": ("A", a_axes(fds=FD)),
    "A-封单0.1~0.3%分支": ("A", a_axes(fds=["0_5pct_1pct", "0_3pct_0_5pct"])),
    "A-封单0.3~0.5%分支": ("A", a_axes(fds=["0_5pct_1pct", "0_1pct_0_3pct"])),
    "A-封单0.5~1%分支": ("A", a_axes(fds=["0_3pct_0_5pct", "0_1pct_0_3pct"])),
    "A-补位分支（1~2%）": ("A", edit(A0, lambda c: c["candidate_filters"]["fallback_when_primary_empty"].update(enabled=False))),
    "A-排除成交额倍率0.8~1.2": ("A", edit(A0, drop_exclude("amount_ratio_bucket"))),
    "A-排除科创板": ("A", edit(A0, drop_exclude("market_segment"))),
    "A-排除北交所前日涨0~3%": ("A", edit(A0, lambda c: c["candidate_filters"].update(exclude_rules=[]))),
    "A-下午封板空仓": ("A", edit(A0, lambda c: c.pop("rolling_research_post_pick_exclude"))),
    "A-排序加分规则（整套）": ("A", edit(A0, lambda c: c["ranking"].update(score_rules=[]))),
    "A-排序连板高度": ("A", edit(A0, lambda c: c["ranking"].update(columns=["profit_source_score"], ascending=[False]))),
}
for col in dict.fromkeys(r["column"] for r in A0["ranking"]["score_rules"]):
    VARIANTS["A-加分规则 %s" % col] = ("A", edit(A0, drop_score(col)))
# ---------- C ----------
C0 = baselines["C"].payload
CS = C0["paper_ab_filtered_strategy"]["c_strategy"]


def c_edit(fn):
    c = copy.deepcopy(C0)
    fn(c["paper_ab_filtered_strategy"]["c_strategy"])
    return c


def drop_profiles(keys):
    return lambda cs: cs.update(condition_profiles=[p for p in cs["condition_profiles"] if p["profile_id"] not in keys])


def drop_condition(keys, column):
    def fn(cs):
        for p in cs["condition_profiles"]:
            if p["profile_id"] in keys:
                p["conditions"] = [x for x in p["conditions"] if x["column"] != column]
    return fn


ids = [p["profile_id"] for p in CS["condition_profiles"]]
groups = {"核心承接": [ids[0]], "强势龙头4~10名": [ids[1]], "强势龙头2~3名": ids[2:5], "30~50只扩展": [ids[5]]}
for label, keys in groups.items():
    VARIANTS["C-分支 %s" % label] = ("C", c_edit(drop_profiles(keys)))
    columns = dict.fromkeys(x["column"] for p in CS["condition_profiles"] if p["profile_id"] in keys for x in p["conditions"])
    for col in columns:
        VARIANTS["C-%s 条件 %s" % (label, col)] = ("C", c_edit(drop_condition(keys, col)))
for i, rule in enumerate(CS["risk_reject_rules"]):
    VARIANTS["C-风险排除 %s" % rule["name"]] = ("C", c_edit(lambda cs, i=i: cs.update(
        risk_reject_rules=[r for j, r in enumerate(cs["risk_reject_rules"]) if j != i])))
VARIANTS["C-排序换手率"] = ("C", c_edit(lambda cs: cs["ranking"].update(columns=["profit_source_score"], ascending=[False])))
VARIANTS["C-排序加分规则（整套）"] = ("C", edit(C0, lambda c: c["ranking"].update(score_rules=[])))


# 现行计划里没核过公告的 C，和第 1 步一样按生产规则不开仓（正式数据里没有；封单改正后 2020 年 2~3 月多出 5 个）
C_GAPS = {(str(r.action_date), str(r.ts_code)) for r in base["legs"]["C"].itertuples()
          if str(r.action_date) in set(map(str, base["c_gaps"]))}


def risks_for(plans):
    """去掉条件后 C 换成别的票：冻结历史里没有核过公告的，按正常处理（所以这些方案的收益偏乐观，只看方向）。"""
    known = dict(c_known)
    for day, rows in plans.items():
        if rows and rows[0]["strategy_leg"] == "C" and (str(day), str(rows[0]["ts_code"])) not in C_GAPS:
            known.setdefault((day, str(rows[0]["ts_code"])), "NORMAL")
    return known


_limited = {}


def limited_for(plans):
    out = {}
    for day in base["days"]:
        first = (plans.get(day) or [None])[0]
        if first and first["strategy_leg"] == "A":
            key = (day, str(first["ts_code"]))
            if key not in _limited:
                _limited[key] = bool(turnover(day, first))
            out[day] = _limited[key]
    return out


def evaluate(legs, leg):
    alone, _ = shadow({leg: legs[leg]})
    nav, detail = shadow(legs)
    flags = ace_confirmed_flags(list(nav.index), nav.to_numpy(), detail, ma_window=60, lag=6)
    plans = ace_plans_by_day(legs)
    equity, trades = replay(base, plans=plans, ace_allowed={str(d): bool(f) for d, f in zip(nav.index, flags)},
                            c_risks=risks_for(plans), a_limited=limited_for(plans))
    return {"alone": alone, "equity": equity, "trades": trades, "nav": market_nav(base, equity, trades), "legs": {leg: legs[leg]}}


def yearly(nav):
    ends = nav.groupby(nav.index.astype(str).str[:4]).last()
    prev = ends.shift(1).fillna(nav.iloc[0])
    return {y: ends[y] / prev[y] - 1 for y in YEARS if y in ends}


results = {}
current = {leg: plan(leg, baselines[leg].payload) for leg in ("A", "C")}
for leg in ("A", "C"):   # 自查：重新生成的计划要和第 1 步一致
    a, b = current[leg], base["legs"][leg]
    assert list(zip(a.signal_date.astype(str), a.ts_code)) == list(zip(b.signal_date.astype(str), b.ts_code)), leg
    results["%s-现行" % leg] = dict(evaluate(current, leg), leg=leg, n=len(current[leg]))
check = results["A-现行"]["equity"]
assert abs(check / base["results"]["现行"][0] - 1).max() < 1e-12
assert limited_for(ace_plans_by_day(current)) == base["a_limited"]   # 面板读数算出的缩量标记和第 1 步相同
print("自查通过：现行计划和净值与第 1 步一致（%.0f 秒）" % (time.time() - t0), flush=True)
VARIANTS["A-整条停用"], VARIANTS["C-整条停用"] = ("A", None), ("C", None)


def work(name):
    leg, payload = VARIANTS[name]
    begin = time.time()
    try:
        legs = dict(current)
        legs[leg] = plan(leg, payload) if payload is not None else current[leg].iloc[0:0]
        return name, dict(evaluate(legs, leg), leg=leg, n=len(legs[leg])), time.time() - begin
    except Exception as exc:
        return name, {"leg": leg, "error": "%s: %s" % (type(exc).__name__, exc)}, time.time() - begin


with multiprocessing.get_context("fork").Pool(int(os.environ.get("WORKERS", "4"))) as pool:
    done = {}
    for name, value, used in pool.imap_unordered(work, list(VARIANTS)):
        done[name] = value
        print("%s：%s（%.0f 秒，累计 %.0f 秒）" % (name, value.get("error") or "计划 %d 条" % value["n"], used, time.time() - t0), flush=True)
results.update({name: done[name] for name in VARIANTS})
legs = dict(current)
equity, trades = replay(base, limit=False)
results["A-缩量限仓"] = {"leg": "A", "n": len(current["A"]), "alone": results["A-现行"]["alone"], "equity": equity, "trades": trades,
                    "nav": market_nav(base, equity, trades), "legs": {}, "note": "只影响组合仓位，单独账户不变"}
truthy = lambda s: s.astype(str).str.lower().isin(["true", "1", "1.0"])
rows = []
for name, r in results.items():
    if "error" in r:
        rows.append({"方案": name, "判定": r["error"]})
        continue
    cur = results["%s-现行" % r["leg"]]
    a, b = yearly(cur["alone"]), yearly(r["alone"])
    counted = [y for y in YEARS if abs(a.get(y, 0)) > 1e-12 or abs(b.get(y, 0)) > 1e-12]
    worse = sum(b.get(y, 0) < a.get(y, 0) - 1e-12 for y in counted)
    since = lambda nav: nav[nav.index.astype(str) >= "20260801"].iloc[-1] / nav[nav.index.astype(str) < "20260801"].iloc[-1] - 1
    row = {"方案": name, "计划数": r["n"], "变差年数": "%d/%d" % (worse, len(counted)),
           "判定": "现行" if name.endswith("现行") else "有用" if worse >= 5 else "拟合嫌疑" if worse <= 2 else "不确定",
           "单独全期倍数": r["alone"].iloc[-1] / r["alone"].iloc[0], "单独8月起%": 100 * since(r["alone"])}
    for label, span in SPANS.items():
        s = span_stats(r["nav"], r["trades"], span)
        row["组合%s倍" % label] = s["倍数"]
        if label == "五年":
            row["组合五年回撤%"] = 100 * s["回撤"]
    row.update({y: round(100 * b.get(y, float("nan")), 1) for y in YEARS})
    rows.append(row)
table = pd.DataFrame(rows)
pd.set_option("display.width", 330, "display.max_columns", 40, "display.max_rows", 200)
print(table.round(2).to_string(index=False))
table.to_csv(folder / "逐个去掉.csv", index=False, encoding="utf-8-sig")
pickle.dump({k: {x: v[x] for x in v if x != "legs"} for k, v in results.items()}, open(folder / "ablate.pkl", "wb"))
print("完成 %.0f 秒" % (time.time() - t0))
