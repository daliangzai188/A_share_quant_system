"""把日线和复权因子做成内存映射面板，给缩量判断和市值换算提速（公式仍用线上函数，只换读数方式）。
不用单独跑：别的脚本读第 1 步存盘时没有面板会自动建，存到第 1 步输出目录的 panel/。
"""
import json
from pathlib import Path

import numpy as np
import pandas as pd

FIELDS = ("open", "high", "low", "close", "pre_close", "amount", "vol")


def build(raw, days, folder):
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    frames, codes = {}, set()
    for day in days:
        f = pd.read_csv(raw / "daily" / (day + ".csv"), dtype={"ts_code": str, "trade_date": str}, encoding="utf-8-sig",
                        usecols=["trade_date", "ts_code"] + list(FIELDS))
        assert len(f) and f.trade_date.eq(day).all() and f.ts_code.is_unique and f.ts_code.notna().all(), day
        a = pd.read_csv(raw / "adj_factor" / (day + ".csv"), dtype={"ts_code": str}, encoding="utf-8-sig", usecols=["ts_code", "adj_factor"])
        frames[day] = f.set_index("ts_code")[list(FIELDS)].astype(float).join(a.drop_duplicates("ts_code", keep="last").set_index("ts_code"), how="outer")
        codes |= set(frames[day].index)
    codes = sorted(codes)
    pos = {c: i for i, c in enumerate(codes)}
    out = {name: np.lib.format.open_memmap(folder / (name + ".npy"), mode="w+", dtype="f8", shape=(len(days), len(codes)))
           for name in FIELDS + ("adj",)}
    for i, day in enumerate(days):
        f = frames.pop(day)
        where = [pos[c] for c in f.index]
        for name in out:
            out[name][i] = np.nan
            out[name][i, where] = f["adj_factor" if name == "adj" else name].to_numpy(float)
    for array in out.values():
        array.flush()
    (folder / "index.json").write_text(json.dumps({"days": list(days), "codes": codes}))


class Panel:
    def __init__(self, folder):
        folder = Path(folder)
        index = json.loads((folder / "index.json").read_text())
        self.days, self.codes = index["days"], np.array(index["codes"], dtype=object)
        self.at, self.pos = {d: i for i, d in enumerate(self.days)}, {c: i for i, c in enumerate(self.codes)}
        self.data = {name: np.load(folder / (name + ".npy"), mmap_mode="r") for name in FIELDS + ("adj",)}
        self.suffix = np.array([c.endswith((".SH", ".SZ", ".BJ")) for c in self.codes])

    def get(self, name, day, code):
        return float(self.data[name][self.at[day], self.pos[code]]) if code in self.pos else float("nan")

    def turnover_bar(self, _path, day):
        """和 src/a_turnover.py 的 _bar 同样的有效行条件、同样的返回值。"""
        i = self.at[day]
        v = {name: np.asarray(self.data[name][i]) for name in FIELDS}
        ok = self.suffix.copy()
        for name in FIELDS:
            ok &= (v[name] > 0) & (v[name] < np.inf)
        ok &= (v["high"] >= v["open"]) & (v["high"] >= v["close"]) & (v["low"] <= v["open"]) & (v["low"] <= v["close"])
        index = pd.Index(self.codes[ok])
        return pd.Series(v["amount"][ok], index=index), pd.Series(v["close"][ok] / v["pre_close"][ok], index=index)

