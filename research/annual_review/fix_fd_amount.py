"""数据准备（可选）：把 2019-11-28~2020-04-20 放大 1000 倍的封单金额改正，另存一份数据目录（快照原件不动）。
做法：新目录里其它行情都用符号链接指回快照；limit_list 逐个文件建硬链接，只有要改的那些天重写成新文件。
判断依据：当天封单金额中位数大于 1e9（正常日子在 2e7~5e7）。
改正后的数据另跑一遍第 1 步，看结论会不会变；正式数字仍用快照原件。
用法：python research/annual_review/fix_fd_amount.py 快照目录 新目录
"""
import os
import re
import sys
from pathlib import Path

import pandas as pd

snap, out = Path(sys.argv[1]) / "files/raw", Path(sys.argv[2]) / "files/raw"
out.mkdir(parents=True, exist_ok=False)
for item in snap.iterdir():
    if item.name != "limit_list":
        (out / item.name).symlink_to(item)
(out / "limit_list").mkdir()
fixed = []
for f in sorted((snap / "limit_list").glob("*.csv")):
    day = re.search(r"\d{8}", f.name).group(0)
    target = out / "limit_list" / f.name
    if day < "20200601":
        t = pd.read_csv(f, dtype=str, encoding="utf-8-sig", keep_default_na=False)
        fd = pd.to_numeric(t.fd_amount, errors="coerce")
        if len(t) and fd.median() > 1e9:
            assert "20191128" <= day <= "20200420", day
            t["fd_amount"] = [("" if pd.isna(v) else repr(round(v / 1000, 2))) for v in fd]
            t.to_csv(target, index=False, encoding="utf-8-sig")
            fixed.append(day)
            continue
        assert not ("20191128" <= day <= "20200420") or not len(t), day
    os.link(f, target)
print("改正 %d 天：%s ~ %s；其余 %d 个文件原样硬链接" % (len(fixed), fixed[0], fixed[-1], len(list((out / "limit_list").glob("*.csv"))) - len(fixed)))
