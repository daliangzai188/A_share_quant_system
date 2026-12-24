"""第 1 步：用这份代码和指定快照，从原始行情整段重建
研究池 → A/C 影子账与停手判定 → M 候选 → L 首选 → ACE+M+L 组合回放，全部中间结果存盘给后面各步用（约 13 分钟）。

只能在导出的代码副本里跑（git archive，见 README.md）：它会把这份代码的 data/raw 换成指向快照的链接。只读快照；不联网、不推送。
实盘每天生成、不进 git 也不在快照里的两样输入（L 每天的首选、C 的风险核查凭据），从同步工作区复制到这份代码里。
用法：python research/annual_review/base_replay.py 快照目录 截止日 输出目录 [同步工作区，默认 ~/Desktop/A_System]
"""
import json
import os
import pickle
import shutil
import sys
import time
from pathlib import Path

SNAP, END, OUT = Path(sys.argv[1]).resolve(), sys.argv[2], Path(sys.argv[3]).resolve()
LIVE = Path(sys.argv[4] if len(sys.argv) > 4 else "~/Desktop/A_System").expanduser().resolve() / "reports"
CODE = Path(__file__).resolve().parents[2]
if (CODE / ".git").exists():
    raise SystemExit("这里是 git 工作区，不能把 data/raw 换掉。先导出一份：git archive HEAD | tar -x -C 新目录，再到新目录里跑")
l_cache = LIVE / "strategy_l/l_picks_cache.json"
l_last = max(json.loads(l_cache.read_text(encoding="utf-8"))["picks"])
if l_last < END:
    raise SystemExit("%s 只算到 %s，还没有 %s，等当晚的 L 信号算完再跑" % (l_cache, l_last, END))
for path in [l_cache] + sorted((LIVE / "c_risk").glob("*.json")):
    target = CODE / "reports" / path.relative_to(LIVE)
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, target)
OUT.mkdir(parents=True, exist_ok=True)
os.environ["A_SYSTEM_DISABLE_NOTIFICATIONS"] = "1"
raw = CODE / "data/raw"
if raw.is_symlink():
    raw.unlink()
elif raw.exists():
    raw.rename(CODE / "data/raw_git")
raw.symlink_to(SNAP / "files/raw")
sys.path.insert(0, str(CODE))
os.chdir(CODE)

import numpy as np  # noqa: E402
import scripts.update_equity_curve_stop as prod  # noqa: E402
from src.a_turnover import replay_turnover  # noqa: E402
from src.ace_m_replay import (RawPrices, UnsettledReplayOutcome, ace_plans_by_day, make_l_outcome,  # noqa: E402
                              make_m_outcome, replay_ace_m_l)
from src.c_risk_history import evidence_gaps, replay_risks  # noqa: E402
from src.equity_curve_stop import ace_confirmed_flags, load_settings  # noqa: E402
from src.five_year_research import FiveYearResearchDatasetBuilder  # noqa: E402
from src.strategy_l import l_allowed_by_day, l_shadow_nav  # noqa: E402
from src.strategy_l_reference import LReference, load_name_history  # noqa: E402
from src.strategy_m import m_sort_for_config  # noqa: E402
from src.strategy_m_reference import MReference  # noqa: E402
from src.suspended_holding import DailySuspensions  # noqa: E402
from src.utils.config import load_json_config  # noqa: E402

assert Path(prod.__file__).resolve().is_relative_to(CODE.resolve())
t0 = time.time()


def log(text):
    print("%6.0fs %s" % (time.time() - t0, text), flush=True)


config = load_json_config(CODE / "config/config.json")
settings = load_settings(config, CODE)
calendar = raw / "trade_calendar.csv"

ds = OUT / "dataset"
if not (ds / "strict_feature_pool.csv").exists():
    builder = FiveYearResearchDatasetBuilder(research_root=ds)
    builder.build_base_tables(start_date=settings.history_start, end_date=END, overwrite=True)
    builder.build_strict_features(float(config.get("fill_model", {}).get("default_planned_buy_amount", 412_500)))
pending = prod.check_volume_ratio_coverage(ds / "strict_feature_pool.csv", END, 0.5)
log("研究池完成；量比待补 %s" % pending)

shadow = prod.build_shadow_replay(project_root=CODE, feature_path=ds / "strict_feature_pool.csv",
                                  sentiment_path=ds / "market_sentiment.csv", calendar_path=calendar,
                                  start=settings.history_start, end=END, work_dir=OUT / "work")
nav = shadow["nav"]
flags = ace_confirmed_flags(list(nav.index), nav.to_numpy(), shadow["detail"],
                            ma_window=settings.ma_window, lag=settings.lag_trading_days)
ace_allowed = {str(d): bool(f) for d, f in zip(nav.index, flags)}
log("影子账 %d 天，末日净值 %.4f，计划 A %d、C %d" % (len(nav), nav.iloc[-1], len(shadow["legs"]["A"]), len(shadow["legs"]["C"])))

START = "20191202"
reference = MReference(raw, sort_by=m_sort_for_config(config))
open_days = [str(d) for d in reference.open_days()]
replay_days = [d for d in open_days if d <= END]
days = [str(d) for d in shadow["action_dates"] if START <= str(d) <= END]
assert days == [d for d in replay_days if d >= START]
m_file = OUT / "m_candidates.pkl"
if m_file.exists():
    m_rows, m_errors = pickle.loads(m_file.read_bytes())
else:
    m_rows, m_errors = {}, {}
    for day in days:
        result = reference(day)
        if str(result.get("status")) != "OK":
            m_errors[day] = str(result.get("error"))
        else:
            m_rows[day] = list(result.get("candidates") or [])
    m_file.write_bytes(pickle.dumps((m_rows, m_errors)))
m_candidates = {d: [str(c["ts_code"]) for c in rows] for d, rows in m_rows.items() if rows}
log("M 候选 %d 天、%d 只；算不出 %s" % (len(m_candidates), sum(map(len, m_candidates.values())), m_errors))

prices = RawPrices(raw)
m_raw_outcome = make_m_outcome(prices, replay_days)
names, list_dates = load_name_history(raw / "stock_basic/stock_basic_all.csv", raw / "namechange/namechange_all.csv")
l_picks = LReference(CODE, raw).all_picks()
l_raw_outcome = make_l_outcome(prices, replay_days, name_on=names.name_on, list_dates=list_dates)
l_nav = l_shadow_nav(replay_days, l_picks, l_raw_outcome)
l_allowed = l_allowed_by_day(l_nav)
missing = [d for d in days if d not in l_picks]
assert not missing, missing[:5]
log("L 首选 %d 天有票，自身停手 %d 天" % (sum(1 for d in days if l_picks[d]), sum(1 for d in days if not l_allowed.get(d, True))))

plans = ace_plans_by_day(shadow["legs"])
c_risks = replay_risks(config, CODE)
gaps = evidence_gaps(days, plans, c_risks)
turnover_flag = replay_turnover(config, raw, open_days)
a_limited = {}
for day in days:
    first = (plans.get(day) or [None])[0]
    if first and first["strategy_leg"] == "A":
        a_limited[day] = bool(turnover_flag(day, first))
log("A 首选 %d 天，其中缩量限仓 %d 天；C 风险凭据缺口 %s" % (len(a_limited), sum(a_limited.values()), gaps))

analysis = dict(config.get("analysis", {}) or {})
fees = {"commission_rate": float(analysis.get("commission_rate", 0.0003)),
        "minimum_commission": float(analysis.get("minimum_commission", 5.0)),
        "transfer_rate": float(analysis.get("transfer_fee_rate", 0.00001)),
        "stamp_schedule": analysis.get("stamp_tax_schedule")}


def frozen(fn):
    cache = {}

    def wrapped(code, day):
        key = (code, day)
        if key not in cache:
            cache[key] = fn(code, day)
        return cache[key]
    wrapped.cache = cache
    return wrapped


m_outcome, l_outcome = frozen(m_raw_outcome), frozen(l_raw_outcome)
result = {}
for name, use_limit in (("现行_没有缩量限仓", False), ("现行", True)):
    result[name] = replay_ace_m_l(days, plans, ace_allowed, m_candidates, m_outcome, l_picks, l_outcome, l_allowed,
                                  c_risks=c_risks, a_turnover=(lambda d, p: a_limited[d]) if use_limit else None,
                                  suspended=DailySuspensions(CODE / "data/raw"), **fees)
    log("%s：%d 笔，按成本记账全程 %.1f 倍" % (name, len(result[name][1]), result[name][0].iloc[-1] / 5e5))

payload = dict(end=END, days=days, replay_days=replay_days, open_days=open_days, legs=shadow["legs"], nav=nav, detail=shadow["detail"],
               ace_allowed=ace_allowed, plans=plans, m_rows=m_rows, m_errors=m_errors, m_candidates=m_candidates,
               m_outcomes={k: ("UNSETTLED", v.status, v.entry_price) if isinstance(v, UnsettledReplayOutcome) else v
                           for k, v in m_outcome.cache.items()},
               l_picks=l_picks, l_outcomes={k: ("UNSETTLED", v.status, v.entry_price) if isinstance(v, UnsettledReplayOutcome) else v
                                            for k, v in l_outcome.cache.items()},
               l_allowed=l_allowed, l_nav=l_nav, c_risks=c_risks, c_gaps=gaps, a_limited=a_limited, fees=fees,
               results={k: (v[0], v[1]) for k, v in result.items()})
(OUT / "base.pkl").write_bytes(pickle.dumps(payload))
log("存盘 %s" % (OUT / "base.pkl"))
last = nav.index[-1]
print(json.dumps({"影子净值末日": [str(last), float(nav.iloc[-1])], "滞后6日净值": float(nav.iloc[-1 - 5]),
                  "60日均线": float(np.mean(nav.to_numpy()[-65:-5]))}, ensure_ascii=False))
