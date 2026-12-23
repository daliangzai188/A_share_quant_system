"""第 2 步：理论口径的收益（开盘价+0.1% 一次买满、收盘价−0.1% 卖出，扣费，按每日收盘市值算回撤）。
先复现第九节“删除 E 后”那一行，再算现行版本（加 A 缩量限仓、历史公告红色排除）。
用法：python research/annual_review/returns.py 第1步输出目录
"""
import sys
import pandas as pd
from _common import SPANS, load, market_nav, read_bans, replay, span_stats

folder = sys.argv[1]
base = load(folder)
bans = read_bans()
rows, navs, books = [], {}, []
for name, kw in (("没有缩量限仓、没有红色排除（对第九节45.16万倍）", dict(limit=False)),
                 ("现行规则，不含红色排除", dict(limit=True)),
                 ("现行规则，含历史红色排除", dict(limit=True, bans=bans))):
    equity, trades = replay(base, **kw)
    nav = market_nav(base, equity, trades)
    navs[name] = nav
    books.append(trades.assign(版本=name))
    for label, span in SPANS.items():
        rows.append({"版本": name, "区间": label, **span_stats(nav, trades, span)})
table = pd.DataFrame(rows)
pd.set_option("display.width", 250, "display.max_columns", 30)
show = table.copy()
for col in ("回撤", "月均", "胜率", "平均", "中位", "最大赚", "最大亏"):
    show[col] = (show[col] * 100).round(2)
show["倍数"] = show["倍数"].round(3)
show["盈亏比"] = show["盈亏比"].round(2)
print(show.to_string(index=False))
table.to_csv("%s/收益口径.csv" % folder, index=False, encoding="utf-8-sig")
pd.DataFrame(navs).to_csv("%s/市值净值.csv" % folder, encoding="utf-8-sig")
pd.concat(books).to_csv("%s/逐笔.csv" % folder, index=False, encoding="utf-8-sig")
for name, nav in navs.items():
    ends = nav.groupby(nav.index.str[:4]).last()
    prev = ends.shift(1)
    prev.iloc[0] = 5e5
    print(name, {y: "%.0f%%" % ((ends[y] / prev[y] - 1) * 100) for y in ends.index})
