"""第 3 步：研究池里每只涨停股，都按 A/C 同一套买卖规则算收益（T+1 开盘买，T+2 / T+3 收盘卖，涨停买不到、
跌停或停牌顺延，双边各 0.1% 滑点，不含费用），作 A、C 选股的比较对象。
用法：python research/annual_review/pool_outcomes.py 第1步输出目录
"""
import os
import pickle
import sys
import time
from pathlib import Path

from _common import CODE
import pandas as pd

folder = Path(sys.argv[1]).resolve()
os.chdir(CODE)
import src.fixed_rule_execution as fx  # noqa: E402

assert Path(fx.__file__).resolve().is_relative_to(CODE.resolve())
end = pickle.loads((folder / "base.pkl").read_bytes())["end"]
pool = pd.read_csv(folder / "dataset/strict_feature_pool.csv", dtype={"trade_date": str, "ts_code": str}, low_memory=False)
pool = pool[pool.trade_date >= "20191201"].sort_values(["trade_date", "ts_code"]).reset_index(drop=True)
print("研究池", len(pool), "行", pool.trade_date.min(), pool.trade_date.max(), "ST", int(pool.is_st.astype(str).str.lower().isin(["true", "1"]).sum()), flush=True)
t0, rows = time.time(), []
for n, (d, group) in enumerate(pool.groupby("trade_date", sort=True)):
    i = fx.DIDX[d]
    for code, name in zip(group.ts_code, group.name.fillna("").astype(str)):
        item = [d, code]
        for hold in (2, 3):
            r = fx.trade_return_details(d, code, hold, name=name, cutoff_date=end)
            item += [r.status, r.exit_date, r.stock_return]
        rows.append(item)
    for old in [k for k in fx._dc if k < d]:   # 只留当天以后的行情，省内存
        fx._dc.pop(old, None)
        fx._afc.pop(old, None)
    if n % 200 == 0:
        print("%5.0fs %s %d" % (time.time() - t0, d, len(rows)), flush=True)
out = pd.DataFrame(rows, columns=["trade_date", "ts_code", "status2", "exit2", "ret2", "status3", "exit3", "ret3"])
out = pool.merge(out, on=["trade_date", "ts_code"], validate="one_to_one")
out.to_pickle(folder / "pool_outcomes.pkl")
print("%5.0fs 完成" % (time.time() - t0), out.status2.value_counts().to_dict(), out.status3.value_counts().to_dict())
