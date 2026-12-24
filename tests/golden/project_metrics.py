#!/usr/bin/env python3
"""项目优化的验收指标（2026-11-14，优化第1步“安全网”）：一条命令算出验收表上的数字，每一步交付都附前后对比。

“生产代码”= 从实盘入口出发、按导入关系（含函数内的延迟导入、按名字调起的脚本）能走到的全部模块：
QMT里的守护进程和它调起的收盘流水线脚本、虚拟机QMT外的检查和转发程序、Windows/Mac上的启动停止和提醒程序。
只解析代码，不运行任何东西，几秒钟算完。

目录约定（2026-11-14 第2步起）：src/、scripts/ 只放生产代码；研究代码在 research/，运维工具在 tools/；
研究和工具可以导入生产代码，生产代码不得导入研究和工具（tests/test_production_modules.py 检查）。

用法：python tests/golden/project_metrics.py            打印验收指标
      python tests/golden/project_metrics.py --modules  打印生产代码清单（tests/golden/expected/production_modules.txt 的内容）
"""
from __future__ import annotations

import argparse
import ast
import io
import json
import re
import subprocess
import sys
import tokenize
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ROOTS = (
    "scripts.trading_daemon",                 # QMT里的守护进程（收盘流水线脚本由它按名字调起）
    "qmt_inner.engine", "qmt_inner.protocol",  # QMT里的交易引擎（和守护进程一起打进QMT包）
    "phase0.qmt_external_checks", "phase0.qmt_notify_forwarder", "phase0.qn_state_sink",   # 虚拟机QMT外
    "start_windows", "stop_windows", "setup_windows",
    "scripts.show_trading_status", "scripts.ensure_windows_runtime", "scripts.qmt_client_guard",
    "scripts.open_sync_status", "scripts.install_mac_vm_watchdog", "scripts.mac_monthly_maintenance_reminder",
)
RESEARCH_PREFIXES = ("research", "optimize", "search", "analyze", "compare", "stress", "backtest", "audit",
                     "validate", "certify")
PRODUCTION_DIRS = ("src", "scripts")
NON_PRODUCTION_DIRS = ("research", "tools")
PACKAGE_INITS = ("src", "src.utils", "src.daemon", "qmt_inner", "research", "tools")  # 包本身，不算模块
SIZING_NUMBERS = ("0.70", "0.825", "0.175", "0.995", "0.85")  # 单票封顶70%、影子账口径82.5%/85%、M 17.5%、合计99.5%
SIZING_SOURCE = "src.portfolio_ace_m"                   # 仓位规则唯一出处
# 交易所板块规则（板块、涨跌停幅度、代码后缀、申报股数）唯一出处；按代码前缀判断板块的写法只许出现在这里（2026-11-15）
MARKET_RULES_SOURCE = "src.market_rules"
LEG_LETTERS = {"A", "C", "M", "L"}   # 策略腿；腿和腿序的唯一出处是 SIZING_SOURCE（src.portfolio_ace_m）
BOARD_PREFIX_CHECK = re.compile(r'startswith\(\(?\s*"(?:4|8|9|6|0|2|3|688|689|300|301|920|830|870|000|001|002|003)"|prefix\[:1\] in')


def module_files(root: Path) -> dict[str, Path]:
    files = {}
    for folder in ("src", "scripts", "research", "tools", "qmt_inner"):
        for path in (root / folder).rglob("*.py"):
            rel = path.relative_to(root).with_suffix("")
            parts = list(rel.parts)
            if parts[-1] == "__init__":
                parts = parts[:-1]
            files[".".join(parts)] = path
    for path in root.glob("*.py"):
        files[path.stem] = path
    for path in (root / "qmt_native_phase0").glob("*.py"):
        files["phase0." + path.stem] = path
    return files


def import_edges(files: dict[str, Path], *, strings: bool = True) -> dict[str, set[str]]:
    """模块之间的依赖。strings=True 时把代码里写着的模块名/脚本文件名也算上（按名字调起的脚本），
    用来圈定生产代码（宁多勿少）；strings=False 只算真正的 import，用来数反向依赖和循环依赖。"""
    edges: dict[str, set[str]] = {name: set() for name in files}
    for name, path in files.items():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            targets = []
            if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                targets.append(node.module)
                targets += [node.module + "." + alias.name for alias in node.names]
            elif isinstance(node, ast.Import):
                targets += [alias.name for alias in node.names]
            elif strings and isinstance(node, ast.Constant) and isinstance(node.value, str):
                value = node.value
                if value.startswith(("scripts.", "src.")):
                    targets.append(value)
                elif value.endswith(".py") and "/" not in value.replace("scripts/", ""):
                    targets.append("scripts." + Path(value).stem)
            for target in targets:
                # 虚拟机脚本的包内绝对导入也须计入生产边界。
                if name.startswith("phase0.") and target.startswith("qmt_native_phase0."):
                    target = "phase0." + target.split(".", 1)[1]
                if target in files and target != name:
                    edges[name].add(target)
    return edges


def closure(edges: dict[str, set[str]], roots) -> set[str]:
    seen, stack = set(), [r for r in roots if r in edges]
    while stack:
        name = stack.pop()
        if name in seen:
            continue
        seen.add(name)
        stack.extend(edges[name])
    return seen


def cycles(edges: dict[str, set[str]]) -> list[list[str]]:
    index, low, on_stack, stack, found, counter = {}, {}, set(), [], [], [0]
    sys.setrecursionlimit(100000)

    def visit(v):
        index[v] = low[v] = counter[0]
        counter[0] += 1
        stack.append(v)
        on_stack.add(v)
        for w in edges[v]:
            if w not in index:
                visit(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            component = []
            while True:
                w = stack.pop()
                on_stack.discard(w)
                component.append(w)
                if w == v:
                    break
            if len(component) > 1:
                found.append(sorted(component))

    for v in edges:
        if v not in index:
            visit(v)
    return found


def production_modules(root: Path = REPO) -> list[str]:
    files = module_files(root)
    return sorted(closure(import_edges(files), ROOTS))


def boundary(root: Path = REPO) -> dict[str, list[str]]:
    """目录边界：src/、scripts/ 里不在生产链上的模块；生产链走到 research/、tools/ 的模块。两项都应为空。"""
    files = module_files(root)
    prod = closure(import_edges(files), ROOTS)
    in_production_dirs = sorted(m for m in files if m.split(".")[0] in PRODUCTION_DIRS and m not in prod
                                and m not in PACKAGE_INITS)
    production_outside = sorted(m for m in prod if m.split(".")[0] in NON_PRODUCTION_DIRS)
    return {"non_production_in_production_dirs": in_production_dirs, "production_reaching_research_or_tools": production_outside}


def metrics(root: Path = REPO) -> dict:
    files = module_files(root)
    edges = import_edges(files)
    imports = import_edges(files, strings=False)
    prod = closure(edges, ROOTS)
    prod_scripts = [m for m in prod if m.startswith("scripts.")]
    research_in_prod = sorted(m for m in prod_scripts if m.split(".", 1)[1].split("_")[0] in RESEARCH_PREFIXES)
    reverse = sorted("%s→%s" % (m, t) for m in prod if m.startswith("src.") for t in imports[m] if t.startswith("scripts."))
    prod_cycles = [c for c in cycles(imports) if any(m in prod for m in c)]
    long_funcs, swallowed, biggest, sizing, board_rules, leg_literals = 0, 0, (0, ""), 0, 0, 0
    for name in prod:
        path = files[name]
        text = path.read_text(encoding="utf-8", errors="replace")
        comments = {tok.start[0] for tok in tokenize.generate_tokens(io.StringIO(text).readline) if tok.type == tokenize.COMMENT}
        if name != SIZING_SOURCE:
            sizing += sum(1 for tok in tokenize.generate_tokens(io.StringIO(text).readline)
                          if tok.type == tokenize.NUMBER and tok.string in SIZING_NUMBERS)
        if name != MARKET_RULES_SOURCE:
            board_rules += sum(1 for line in text.splitlines() if BOARD_PREFIX_CHECK.search(line))
        lines = text.count("\n")
        if lines > biggest[0]:
            biggest = (lines, str(path.relative_to(root)))
        for node in ast.walk(ast.parse(text)):
            if name != SIZING_SOURCE and isinstance(node, (ast.Tuple, ast.List, ast.Set)) and len(node.elts) >= 2 and all(
                    isinstance(e, ast.Constant) and e.value in LEG_LETTERS for e in node.elts):
                leg_literals += 1  # 写死的腿组合（如 ("A", "C")），应引用 src.portfolio_ace_m 的名字
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.end_lineno - node.lineno + 1 > 200:
                long_funcs += 1
            if (isinstance(node, ast.ExceptHandler) and len(node.body) == 1 and isinstance(node.body[0], ast.Pass)
                    and not any(node.lineno <= line <= node.body[0].lineno for line in comments)):
                swallowed += 1  # 捕获后直接 pass、又没写为什么可以忽略
    prod_text = "\n".join(files[m].read_text(encoding="utf-8", errors="replace") for m in prod)
    config = json.loads((root / "config" / "config.json").read_text(encoding="utf-8"))
    used = [k for k in config if ('"%s"' % k) in prod_text or ("'%s'" % k) in prod_text]
    try:
        tracked = subprocess.run(["git", "-C", str(root), "ls-files", "data"], capture_output=True, text=True,
                                 timeout=60).stdout.split()
        data_in_git = len(tracked)
    except (OSError, subprocess.SubprocessError):
        data_in_git = None
    vm_copies = sum(1 for p in (root / "qmt_native_phase0" / "qmt_external_checks.py",
                                root / "qmt_native" / "vm_scripts" / "qmt_external_checks.py") if p.exists())
    edge_rules = boundary(root)
    return {
        "生产代码模块数": len(prod),
        "src/和scripts/里的非生产模块": len(edge_rules["non_production_in_production_dirs"]),
        "生产代码导入research/tools": len(edge_rules["production_reaching_research_or_tools"]),
        "生产代码依赖的研究/验证类脚本": len(research_in_prod),
        "src反向依赖scripts（生产代码，真实导入）": len(reverse),
        "循环依赖组（含生产模块，真实导入）": len(prod_cycles),
        "最大的生产文件（行）": "%d（%s）" % biggest,
        "仓位数字写死在唯一出处之外（处）": sizing,
        "交易所板块规则写在唯一出处之外（处）": board_rules,
        "策略腿组合写死在唯一出处之外（处）": leg_literals,
        "生产代码里超过200行的函数": long_funcs,
        "生产代码里捕获错误后直接pass且没写原因": swallowed,
        "config.json段数（生产在读/全部）": "%d/%d" % (len(used), len(config)),
        "git跟踪的行情数据文件": data_in_git,
        "主仓库里的虚拟机检查脚本份数": vm_copies,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--modules", action="store_true")
    args = parser.parse_args()
    if args.modules:
        print("\n".join(production_modules()))
        return 0
    for key, value in metrics().items():
        print("%s：%s" % (key, value))
    return 0


if __name__ == "__main__":
    sys.exit(main())
