"""第 9 步：M、L 的去留（AGENTS.md 第二十六节写死的判法）。
- M：只用 ACE（甲v1：停手日不开新仓、没有 M）和 ACE+M 比样本外月均；另列现行框架里去掉 M。
- L：ACE+M+L 和去掉 L 比样本外月均。
样本外=2019-12~2023-07 加 2026-08 起；样本内=2023-08~2026-07。净值按每日收盘市值。
用法：python research/annual_review/keep_or_drop.py 第1步输出目录
"""
import sys

from _common import SPANS, SUSPENDED, load, market_nav, read_bans, replay, span_stats
import pandas as pd
import src.ace_m_replay as engine

folder = sys.argv[1]
base, bans = load(folder), read_bans()
pd.set_option("display.width", 250, "display.max_columns", 40, "display.max_rows", 200)


def months(nav):
    front, inside = nav[nav.index <= "20230731"], nav[(nav.index >= "20230731") & (nav.index <= "20260731")]
    edge = nav[nav.index <= "20230731"].iloc[-1], nav[nav.index <= "20260731"].iloc[-1]
    first, last = nav.iloc[0], nav.iloc[-1]
    n_in, n_front, n_back = len(inside) - 1, len(front) - 1, (nav.index > "20260731").sum()
    out = (edge[0] / first) * (last / edge[1])
    return {"样本内月均%": 100 * ((edge[1] / edge[0]) ** (21 / n_in) - 1), "样本外月均%": 100 * (out ** (21 / (n_front + n_back)) - 1),
            "其中早期月均%": 100 * ((edge[0] / first) ** (21 / n_front) - 1), "其中8月起月均%": 100 * ((last / edge[1]) ** (21 / max(n_back, 1)) - 1)}


def row(name, equity, trades):
    nav = market_nav(base, equity, trades)
    drop = float((1 - nav / nav.cummax()).max())
    out = {"方案": name, **months(nav), "全期回撤%": 100 * drop, "笔数": len(trades)}
    for label, span in SPANS.items():
        s = span_stats(nav, trades, span)
        out[label + "倍"] = s["倍数"]
        if label in ("五年", "8月以来"):
            out[label + "回撤%"] = 100 * s["回撤"]
    return out, nav


args = (base["days"], base["plans"], base["ace_allowed"])
rows = [row("只用ACE（停手日不开仓，没有M、L）", *engine.replay_ace_m(*args, {}, base["m_outcome"], use_m=False, ace_halted_weight=0.0,
                                                       suspended=SUSPENDED, **base["fees"]))[0],
        row("ACE+M（旧框架，没有L）", *engine.replay_ace_m(*args, base["m_candidates"], base["m_outcome"], suspended=SUSPENDED, **base["fees"]))[0]]
for name, change in (("现行 ACE+M+L", {}), ("现行框架去掉M", {"m_candidates": {}}), ("现行框架去掉L", {"l_picks": {}})):
    for label, use in (("", frozenset()), ("（含红色排除）", bans)):
        rows.append(row(name + label, *replay(base, bans=use, **change))[0])
table = pd.DataFrame(rows)
print(table.round(2).to_string(index=False))
table.to_csv(folder + "/去留.csv", index=False, encoding="utf-8-sig")
