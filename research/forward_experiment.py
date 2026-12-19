"""先登记、再复算、最后独立核验的离线实验入口。"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import platform
import re
import subprocess
import tempfile

import numpy as np
import pandas as pd

from research import forward_validation as validation


ROOT = Path(__file__).resolve().parents[1]
INPUTS = ("calendar", "nav", "trades", "factors", "parameters")
OUTPUTS = ("folds.csv", "summary.csv", "decay.csv")
DATES = ("rules_frozen", "thresholds_frozen", "first_validation", "live_since")


def digest(path):
    with path.open("rb") as src:
        h = hashlib.sha256()
        for block in iter(lambda: src.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"


def identity(paths, plan):
    fields = {"model", "start", "end", "seed", "capital", "source_commit", "costs", "dataset_as_of",
              "hypothesis", "prior_use", *DATES}
    if set(plan) != fields or any(plan[k] in ("", None) for k in fields.difference(DATES)):
        raise ValueError("实验方案字段缺失或未知")
    if plan["model"] not in ("minute", "daily") or not re.fullmatch("[0-9a-f]{40}", plan["source_commit"]):
        raise ValueError("需要明确成交模型与回放源版本")
    if not isinstance(plan["seed"], int) or plan["seed"] < 0 or not float(plan["capital"]) > 0:
        raise ValueError("随机种子或等效资金无效")
    for key in ("start", "end", "dataset_as_of", *DATES):
        if plan[key] is not None:
            validation.date(plan[key])
    if plan["end"] > plan["dataset_as_of"]:
        raise ValueError("数据截止早于验证结束")
    first = plan["first_validation"]
    if first and any(not plan[k] or first <= plan[k] for k in DATES[:2]):
        raise ValueError("首次验证须晚于两项冻结日期")
    if set(paths) != set(INPUTS):
        raise ValueError("输入不完整")
    version = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    sources = (Path(__file__), Path(validation.__file__))
    info = dict(schema=1, plan=plan, analysis_commit=version,
                code={s.name: digest(s) for s in sources},
                inputs={k: digest(p) for k, p in paths.items()},
                versions=dict(python=platform.python_version(), numpy=np.__version__, pandas=pd.__version__),
                interpretation="历史固定规则时间外推，参数使用过的时期不能作为独立盲测",
                settings=dict(train_months=36, step_months=3, decay_months=12, bootstrap=15000))
    info["id"] = hashlib.sha256(encode(info).encode()).hexdigest()
    return info


def execute(action, directory, paths, plan):
    directory = directory.resolve()
    if directory == ROOT or ROOT in directory.parents:
        raise ValueError("实验结果须写在项目外")
    stamp = identity(paths, plan)
    manifest = directory / "registered.json"
    if action == "register":
        directory.mkdir(parents=True, exist_ok=False)
        manifest.write_text(encode(stamp), encoding="utf-8")
        return stamp["id"]
    if manifest.read_text(encoding="utf-8") != encode(stamp):
        raise ValueError("登记后输入、方案、版本或环境已变化")
    if action not in ("run", "verify"):
        raise ValueError("未知操作")
    if action == "run" and set(directory.iterdir()) != {manifest}:
        raise FileExistsError("已有输出或未完成的实验，请另行登记")
    tables = validation.run(paths, plan)
    with tempfile.TemporaryDirectory(dir=directory) as temp:
        stage = Path(temp)
        for key in OUTPUTS:
            tables[key].to_csv(stage / key, index=False, encoding="utf-8-sig", float_format="%.17g")
        checks = {key: digest(stage / key) for key in OUTPUTS}
        receipt = dict(id=stamp["id"], outputs=checks)
        (stage / "results.json").write_text(encode(receipt), encoding="utf-8")
        if identity(paths, plan) != stamp or manifest.read_text(encoding="utf-8") != encode(stamp):
            raise ValueError("运行期间输入或版本改变")
        for name in (*OUTPUTS, "results.json"):
            dest = directory / name
            if action == "run":
                # 同一目录创建硬链接，不覆盖并发写入者。结果清单最后落盘。
                dest.hardlink_to(stage / name)
            elif not dest.is_file() or digest(dest) != digest(stage / name):
                raise ValueError(f"{name} 与独立复算不一致")
    return stamp["id"]


def compare(first, second):
    """报告两个已登记实验的差异，避免将换口径误读成优化。"""
    def load(path):
        info = json.loads((path / "registered.json").read_text(encoding="utf-8"))
        result = json.loads((path / "results.json").read_text(encoding="utf-8"))
        name = info.pop("id")
        if (hashlib.sha256(encode(info).encode()).hexdigest() != name or result["id"] != name
                or result["outputs"] != {k: digest(path / k) for k in OUTPUTS}):
            raise ValueError("实验记录或结果与摘要不一致")
        return {**info, "outputs": result["outputs"]}
    a, b = load(first), load(second)
    return {key: [a.get(key), b.get(key)] for key in sorted(set(a) | set(b)) if a.get(key) != b.get(key)}


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="action", required=True)
    for action in ("register", "run", "verify"):
        sub = commands.add_parser(action)
        for key in ("directory", "plan", *INPUTS):
            sub.add_argument("--" + key, required=True, type=Path)
    diff = commands.add_parser("compare")
    diff.add_argument("first", type=Path)
    diff.add_argument("second", type=Path)
    args = cli.parse_args()
    if args.action == "compare":
        print(encode(compare(args.first, args.second)))
    else:
        print(execute(args.action, args.directory, {k: getattr(args, k) for k in INPUTS},
                      json.loads(args.plan.read_text(encoding="utf-8"))))


if __name__ == "__main__":
    main()
