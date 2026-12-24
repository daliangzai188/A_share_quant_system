"""年度复核计算共用：代码和数据的位置、分段日期、读第 1 步存盘、把按成本记账的净值换成每日持仓市值、分段统计。只读。做法见 README.md。"""
import os
import pickle
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
CODE = HERE.parents[1]   # 导出的整份代码；base_replay.py 会把它的 data/raw 指向快照
sys.path.insert(0, str(CODE))
os.environ["A_SYSTEM_DISABLE_NOTIFICATIONS"] = "1"

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from src.ace_m_replay import RawPrices, UnsettledReplayOutcome, make_l_outcome, make_m_outcome, replay_ace_m_l  # noqa: E402
from src.strategy_l_reference import load_name_history  # noqa: E402
from src.suspended_holding import DailySuspensions  # noqa: E402

RAW = CODE / "data/raw"
SUSPENDED = DailySuspensions(RAW)   # 停牌锁住的旧仓不占名额，和实盘同一判断；传 suspended=None 就是旧规则
# docs/equity_curve_stop.md 第九节现行收益口径的分段：早两年样本外、三年样本内、2026-08 起
SPANS = {"五年": ("20210801", "20260731"), "早两年": ("20210801", "20230731"), "后三年": ("20230801", "20260731"),
         "8月以来": ("20260801", "20991231")}
# 选股强弱的分段：早期（定规则时没用过）、定规则用的三年、定完以后；规律性按年看，新的一年满了再加进来
SEG = [("2020-01~2023-07 早期", "20200101", "20230731"), ("2023-08~2026-07 定规则三年", "20230801", "20260731"),
       ("2026-08 起", "20260801", "20991231")]
YEARS = [str(y) for y in range(2020, 2027)]


def load(folder):
    """读第 1 步存盘。买卖结果先查存盘的表；方案变化后在新的日子开仓、表里没有的，用同一份行情和同一个函数现算。"""
    base = pickle.loads((Path(folder) / "base.pkl").read_bytes())
    names, list_dates = load_name_history(RAW / "stock_basic/stock_basic_all.csv", RAW / "namechange/namechange_all.csv")
    prices = RawPrices(RAW, cached_days=64)

    def back(book, make):
        table = {k: UnsettledReplayOutcome(v[1], v[2]) if isinstance(v, tuple) and v and v[0] == "UNSETTLED" else v
                 for k, v in book.items()}
        raw = []

        def outcome(code, day):
            if (code, day) not in table:
                raw or raw.append(make())
                table[(code, day)] = raw[0](code, day)
            return table[(code, day)]
        outcome.table = table
        return outcome
    use_panel(folder)
    base["m_outcome"] = back(base["m_outcomes"], lambda: make_m_outcome(prices, base["replay_days"]))
    base["l_outcome"] = back(base["l_outcomes"], lambda: make_l_outcome(prices, base["replay_days"], name_on=names.name_on,
                                                                        list_dates=list_dates))
    return base


def replay(base, *, bans=frozenset(), limit=True, **changes):
    """现行规则的组合回放；bans 是（买入日, 代码）红色排除，A/C、L 首选命中当天不开、不递补，M 去掉该票后按原序顺延。"""
    v = {k: changes.get(k, base[k]) for k in ("days", "plans", "ace_allowed", "m_candidates", "m_outcome",
                                              "l_picks", "l_outcome", "l_allowed", "c_risks")}
    plans, picks, cands = v["plans"], v["l_picks"], v["m_candidates"]
    if bans:
        plans = {d: ([] if rows and (d, str(rows[0]["ts_code"])) in bans else rows) for d, rows in plans.items()}
        picks = {d: ([] if codes and (d, codes[0]) in bans else codes) for d, codes in picks.items()}
        cands = {d: [c for c in codes if (d, c) not in bans] for d, codes in cands.items()}
    limited = changes.get("a_limited", base["a_limited"])
    return replay_ace_m_l(v["days"], plans, v["ace_allowed"], cands, v["m_outcome"], picks, v["l_outcome"], v["l_allowed"],
                          c_risks=v["c_risks"], a_turnover=(lambda d, p: limited.get(d, False)) if limit else None,
                          suspended=changes.get("suspended", SUSPENDED), **base["fees"])


def use_panel(folder):
    """市值换算和缩量判断改从面板取数（见 _panel.py）；没建过就现建。"""
    import src.a_turnover as turnover
    from _panel import Panel, build
    folder = Path(folder)
    if not (folder / "panel/index.json").exists():
        end = pickle.loads((folder / "base.pkl").read_bytes())
        build(RAW, [d for d in end["open_days"] if "20191101" <= d <= end["end"]], folder / "panel")
    global _panel
    _panel = Panel(folder / "panel")
    turnover._bar = _panel.turnover_bar
    return _panel


_panel = None


def market_nav(base, equity, trades):
    """逐日收盘估值：按成本记账的权益 + 持仓浮动盈亏（卖出日直接用实得金额）。"""
    days = [str(d) for d in equity.index]
    at = {d: i for i, d in enumerate(days)}
    fee, low, transfer = base["fees"]["commission_rate"], base["fees"]["minimum_commission"], base["fees"]["transfer_rate"]
    gain = np.zeros(len(days))
    for tr in trades.sort_values("action_date").itertuples(index=False):
        cost = tr.weight * equity[tr.action_date]
        gross = cost / (1 + fee + transfer)
        if gross * fee < low:
            gross = (cost - low) / (1 + transfer)
        entry = _panel.get("open", tr.action_date, tr.ts_code) * 1.001 * _panel.get("adj", tr.action_date, tr.ts_code)
        assert entry > 0, (tr.action_date, tr.ts_code)
        value = gross
        for i in range(at[tr.action_date], at[tr.exit_date] + 1):
            if days[i] == tr.exit_date:
                value = cost * (1 + tr.ret)
            else:
                close, adj, vol = (_panel.get(x, days[i], tr.ts_code) for x in ("close", "adj", "vol"))
                if vol > 0 and adj > 0:
                    value = gross * close * adj / entry
            gain[i] += value - cost
    return pd.Series(equity.to_numpy() + gain, index=days)


def span_stats(nav, trades, span):
    a, b = span
    before = nav[nav.index < a]
    part = pd.concat([before.iloc[-1:], nav[(nav.index >= a) & (nav.index <= b)]]) if len(before) else nav[nav.index <= b]
    rows = trades[(trades.action_date >= a) & (trades.action_date <= b)]
    ret = rows.ret.astype(float)
    streak = longest = 0
    for x in rows.sort_values(["exit_date", "action_date"]).ret:
        streak = streak + 1 if x <= 0 else 0
        longest = max(longest, streak)
    wins, losses = ret[ret > 0], ret[ret <= 0]
    n = len(part) - 1
    return {"倍数": part.iloc[-1] / part.iloc[0], "回撤": float((1 - part / part.cummax()).max()),
            "月均": (part.iloc[-1] / part.iloc[0]) ** (21 / n) - 1 if n > 0 else np.nan, "笔数": len(ret),
            "胜率": float((ret > 0).mean()) if len(ret) else np.nan, "平均": ret.mean(), "中位": ret.median(),
            "盈亏比": wins.mean() / -losses.mean() if len(wins) and len(losses) else np.nan,
            "最大赚": ret.max(), "最大亏": ret.min(), "最长连亏": longest}


def verdict(excess, since="20260801"):
    """选股是不是变弱（写死，见 README.md）：excess 是按日期排好的（日期, 超额）；新样本平均为负、并且低于历史上同笔数连续窗口的
    第 10 百分位=变弱，只满足一条=存疑。返回（笔数, 平均, 第10百分位, 历史中位, 排在第几百分位, 判定）。"""
    now = np.array([x for d, x in excess if d >= since], dtype=float)
    old = np.array([x for d, x in excess if d < since], dtype=float)
    if not len(now) or len(old) < len(now):
        return len(now), np.nan, np.nan, np.nan, np.nan, "样本不够"
    windows = np.convolve(old, np.ones(len(now)) / len(now), "valid")
    mean, p10 = now.mean(), np.quantile(windows, .1)
    weak = [mean < 0, mean < p10]
    return (len(now), mean, p10, np.median(windows), (windows < mean).mean(),
            "变弱" if all(weak) else "存疑" if any(weak) else "没有变弱")


def read_bans(path=HERE / "historical_red_bans.csv"):
    frame = pd.read_csv(path, dtype=str)
    return frozenset(zip(frame.day, frame.code))
