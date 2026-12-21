#!/usr/bin/env python3
"""QMT 换版核对（2026-11-26）：换版后补跑的收盘流水线和换版前逐项对比，代替手工挑日志看。

只读 QMT 策略日志（XtClient_FormulaOutput_YYYYMMDD.log）的副本，不连 QMT、不碰交易、不写任何文件。日志在虚拟机上，
换版时用 qmt_native/切换上线手册_QMT原生版.md 附录里的 PowerShell 循环每 60 秒复制到 C:\\A_System\\reports\\qmt_native\\，
Syncthing 同步到本机同名目录（*.tmp 不同步，复制到一半的文件不会过来）。

  python3 tools/qmt_switch_check.py                        核对日志里最近一次启动
  python3 tools/qmt_switch_check.py --release 发布号        核对指定发布号的那次启动（换版时用它：没看到这个发布号的启动行就继续等）
  python3 tools/qmt_switch_check.py --watch 60             还没出结果时每 60 秒重读一次，最多等 60 分钟
  python3 tools/qmt_switch_check.py --logs 文件 [文件 …]     指定日志文件（默认 reports/qmt_native/ 下全部）

  python3 tools/qmt_switch_check.py --release 发布号 --confirm3-reference 独立回放判定.json
     仅用于含 D 的旧版迁移到三笔确认，两版均已持仓、同为停手。默认仍逐字比较。
  python3 tools/qmt_switch_check.py --release 发布号 --retire-e-reference 独立回放判定.json
     仅用于删除 E（2026-12-18）的换版：换版前用新代码在数据副本上独立算出⑬判定，
     期望值 = 旧日志去掉 E 的那一步和 E 说明行、计划框按 A>C 改写、⑬换成独立判定，其余逐行比较。

核对项（全部满足才算通过）：
  1. 新版本以实盘模式启动；交易恢复门禁通过；推送了“✅ 程序与账户已恢复正常”；启动后的日志里没有 Traceback。
  2. 启动后补跑的收盘流水线全部步骤完成（删除 E 后 13 步，之前 14 步；目标日就是启动后第一次流水线的目标日）。
  3. 和换版前同一目标日最后一次完成的流水线逐项相同：步骤名单、各步结果行（采集、涨停数据、清洗、动态特征、成交概率、
     增强因子、A/C、M 信号）、⑬停手判定、信号就绪审计与明日开盘因子检查两个完整段落的每一行
     （市场环境、数据口径、A/C 逐层漏斗、停止点、漏斗统计、明日因子检查）。
  4. 换版前最后一个和补跑完成后第一个“决策优先级流程图/开仓决策链”计划框（信号日、操作日相同）逐行相同；框里有
     A/C 每条腿的结论和最终开仓计划。交易日盘中（09:15–15:00）启动的，框会随成交变化，只列出、不比对；
     周末和节假日按交易日历（data/raw/trade_calendar.csv）不算盘中，照常比对（日历读不了才按钟点判断）。
  5. 最新交易账户状态是“登录成功”。交易日没恢复判不通过；非交易日（券商常做维护）没恢复时结论是“还没出结果”，
     等恢复登录成功再判，不会判通过。
只提示、不判失败的差异（换版前后运行方式或账户状态不同时本来就会变，结论已由第 4 项的计划框严格比对）：
  - 正常收盘才打印的“【明日候选】”和开仓计划推送（补跑时账户门禁还没通过，不打印）；
  - 取决于当时持仓的说明行：E策略优先级结论、E信号脚本说明（E 2026-12-18 删除前的旧日志才有）；
  - “特征已加载 … 行数”（QMT 重启后内存里的特征表只补最近几天，行数比正常收盘少；用到的结果行仍逐字比对）。
启动到补跑后第一个计划框之间的 ERROR 行全部列出，供人看一眼。
盘后 13 步同版规则：仅当一侧缺整对 M 结果行、另一侧无候选，才用两轮已提交的实盘快照
交叉核对信号、运行记录和汇总，按快照复算两行；缺证据、其他行不同或有候选均不豁免。

发布号写错时（日志里有代码摘要相同、时间戳不同的启动行）直接报出来，不空等。

退出码：0 通过；1 有不一致或失败；3 还没出结果（还没看到新版本的启动行、补跑没完成，或补跑后的第一个计划框还没打印）；
4 没有可比的基准（缺换版前的日志，或换版前同一目标日的流水线被这次重启打断、没跑完）。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import zlib
import csv
import json
import math
import re
import sys
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
DEFAULT_LOG_DIR = ROOT / "reports" / "qmt_native"
TRADE_CALENDAR = ROOT / "data" / "raw" / "trade_calendar.csv"
STRATEGY = "A_SYSTEM_QMT_INNER"  # 实盘副本的策略文件名（QMT 日志 reqid 里带它）

HEAD = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}),\d{3} \[\w+\] \[0x[0-9a-fA-F]+\] reqid = (.*?), output = (.*)$")
LOG_LINE = re.compile(r"^\[A_SYSTEM_LOG\] (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) \| (.*)$")
STARTED = re.compile(r"^\[A_SYSTEM\] started: mode=(\w+) release=(\S+)")
RUN_START = re.compile(r"^===== 收盘流水线（目标日期 (\d{8})）=====$")
RUN_STEP_DONE = re.compile(r"^收盘流水线进度：(\d+)/(\d+) (.*) 完成$")
RUN_THREAD_END = "收盘/采集流水线线程结束"
RUN_STOPPED = "本次收盘流水线停止"
BLOCK_START = "收盘流水线候选产物统计"
FACTOR_START = "----- 明日开盘因子就绪检查："
BLOCK_END = "明日开盘因子就绪检查结束"
BOX_START = "决策优先级流程图"
BOX_DATES = re.compile(r"^┃ 信号日：(\d{8})；操作日：(\d{8})")
RESULT_LINE = re.compile(
    r"^(采集结果：|涨停数据状态：|清洗结果：|动态特征：|成交概率：|增强因子：|A/C策略状态：|A/C候选分布：|\s*E策略：|"
    r"\s*\[run_strategy_m_signal\.py\] (M 信号 |\{)|\s*\[update_equity_curve_stop\.py\] EQUITY_CURVE_STOP )")
STOP_DECISION = re.compile(r"EQUITY_CURVE_STOP (\d{8}) .*")
AUDIT_START = "----- 信号就绪审计："
AUDIT_END = "----- 信号就绪审计结束 -----"
# 只提示、不判失败的行（见文件开头说明）；E 2026-12-18 删除后只出现在旧日志里
ACCOUNT_RELATED = re.compile(r"^\s*E策略：|E信号脚本")
STEP_TOTALS = (13, 14)  # 删除 E 后 13 步，之前 14 步
RETIRED_E_STEP = "⑦ E 信号生成（板块neutral+换手率降序）"
RENAMED_M_STEP = ("⑦M M 信号生成（20cm强势涨停接力）", "⑦ M 信号生成（20cm强势涨停接力）")
FEATURE_ROWS = re.compile(r"特征已加载: .*, 行数: \d+$")
# 其它线程（账户心跳、健康播报、启动检查）在流水线运行时插进来的行，不属于流水线结果
NOISE = re.compile(r"\[账户\]|账户快照|QMT查询通道|^notify:|status: trading|全策略净值快照|需要平仓|收盘卖门禁|下次任务|"
                   r"启动检查|启动补检|交易恢复门禁|QMT启动门禁|交易日历已覆盖|守护进程启动|health_beacon|健康播报|"
                   r"健康检查异常")


def norm(text: str) -> str:
    """去掉和结果无关、每次运行都会变的部分：用时、临时目录。"""
    text = re.sub(r"用时\s*[\d.]+\s*(秒|s)", "用时*", text)
    text = re.sub(r"/tmp/[^/\s]+/", "/tmp/*/", text)
    return text.rstrip()


@dataclass
class Entry:
    seq: int
    qmt_time: str  # QMT 日志这一条的时间（续行沿用所在条目的时间）
    payload: str


@dataclass
class Run:
    target: str
    start_seq: int
    start_time: str
    end_seq: int | None = None
    end_time: str = ""
    steps_done: list[str] = field(default_factory=list)
    steps_total: int = 0
    step_numbers: list[tuple[int, int]] = field(default_factory=list)
    results: list[str] = field(default_factory=list)
    block: list[str] = field(default_factory=list)
    broadcast: list[str] = field(default_factory=list)  # 候选产物统计里审计之前的部分（正常收盘的明日候选播报）
    stopped: bool = False
    thread_ended: bool = False
    completion_seen: bool = False
    sections_ok: bool = False

    @property
    def complete(self) -> bool:
        return (not self.stopped and self.thread_ended and self.completion_seen and self.sections_ok
                and self.steps_total in STEP_TOTALS
                and self.step_numbers == [(n, self.steps_total) for n in range(1, self.steps_total + 1)])

    @property
    def stop_decision(self) -> str:
        for line in self.results:
            m = STOP_DECISION.search(line)
            if m:
                return m.group(0)
        return ""


def read_entries(paths: list[Path], strategy: str = STRATEGY) -> list[Entry]:
    """按文件名（日期）顺序读出实盘副本的每一行输出；续行归到它所在的条目。"""
    out: list[Entry] = []
    seq = 0
    for path in sorted(paths, key=lambda p: p.name):
        keep = False
        qmt_time = ""
        with open(path, encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                raw = raw.rstrip("\r\n")
                m = HEAD.match(raw)
                if m:
                    qmt_time, reqid, payload = m.group(1), m.group(2), m.group(3)
                    keep = strategy in reqid
                elif keep:
                    payload = raw
                else:
                    continue
                if not keep:
                    continue
                if payload.startswith("[A_SYSTEM_NOTIFY"):
                    payload = urllib.parse.unquote(payload)
                out.append(Entry(seq, qmt_time, payload))
                seq += 1
    return out


def log_msg(payload: str) -> tuple[str, str] | None:
    m = LOG_LINE.match(payload)
    return (m.group(1), m.group(2)) if m else None


def _split_sections(run: Run, rows: list[str]) -> None:
    """保留两个段落的完整内容，统一按审计、因子顺序比较。中间的候选播报另列。"""
    audit = [j for j, s in enumerate(rows) if s.startswith(AUDIT_START)]
    audit_end = [j for j, s in enumerate(rows) if s == AUDIT_END]
    factors = [j for j, s in enumerate(rows) if s.startswith(FACTOR_START)]
    factor_end = [j for j, s in enumerate(rows) if s == "----- " + BLOCK_END + " -----"]
    if not (len(audit) == len(audit_end) == len(factor_end) == 1 and len(factors) <= 1):
        return
    a, z, end = audit[0], audit_end[0], factor_end[0]
    if z <= a + 1 or rows[a] != f"{AUDIT_START}{run.target} -----":
        return
    # 旧日志先打印审计，紧接着因子明细（可能没有起始标题）。新流程先校验因子再发布计划。
    if z < end:
        if factors and factors[0] != z + 1:
            return
        f = z + 1
        run.broadcast = rows[:a]
    elif end < a and factors:
        f = factors[0]
        run.broadcast = rows[:f] + rows[end + 1:a]
    else:
        return
    if end <= f + int(bool(factors)):
        return
    if factors and not rows[f].startswith(f"{FACTOR_START}signal_date={run.target} "):
        return
    run.block = rows[a:z + 1] + rows[f:end + 1]
    run.sections_ok = True


def find_runs(entries: list[Entry]) -> list[Run]:
    runs: list[Run] = []
    cur: Run | None = None
    rows: list[str] | None = None
    for e in entries:
        if STARTED.match(e.payload) and cur is not None:  # 重启打断了正在跑的流水线
            cur.end_seq, cur.end_time, cur = e.seq, e.qmt_time, None
            rows = None
            continue
        parsed = log_msg(e.payload)
        if not parsed:
            continue
        ts, msg = parsed
        m = RUN_START.match(msg)
        if m:
            if cur is not None:
                cur.end_seq, cur.end_time = e.seq, ts
            cur = Run(m.group(1), e.seq, ts)
            runs.append(cur)
            rows = None
            continue
        if cur is None:
            continue
        if RUN_THREAD_END in msg:
            cur.thread_ended = True
            cur.end_seq, cur.end_time, cur = e.seq, ts, None
            rows = None
            continue
        if RUN_STOPPED in msg:
            cur.stopped = True
        step = RUN_STEP_DONE.match(msg)
        if step:
            cur.steps_done.append(step.group(3))
            cur.steps_total = int(step.group(2))
            cur.step_numbers.append((int(step.group(1)), cur.steps_total))
        if BLOCK_START in msg:
            if rows is not None or cur.completion_seen:
                cur.stopped = True
            rows = []
            continue
        if msg == "===== 收盘流水线完成 =====" or msg.startswith(f"离线数据维护完成：{cur.target} "):
            if rows is not None and cur.steps_total in STEP_TOTALS and len(cur.steps_done) == cur.steps_total:
                _split_sections(cur, rows)
                cur.completion_seen = True
            rows = None
            continue
        if rows is not None:
            if not NOISE.search(msg):
                rows.append(norm(msg))
            continue
        if RESULT_LINE.match(msg) and not NOISE.search(msg):
            cur.results.append(norm(msg))
    return runs


@dataclass
class Box:
    seq: int
    time: str
    lines: list[str]

    @property
    def dates(self) -> tuple[str, str] | None:
        for line in self.lines:
            m = BOX_DATES.match(line)
            if m:
                return m.group(1), m.group(2)
        return None


def find_boxes(entries: list[Entry]) -> list[Box]:
    boxes: list[Box] = []
    cur: Box | None = None
    for e in entries:
        if cur is not None:
            if e.payload.startswith("┃"):
                cur.lines.append(e.payload.rstrip())
                continue
            cur = None
        parsed = log_msg(e.payload)
        if parsed and BOX_START in parsed[1]:
            cur = Box(e.seq, parsed[0], [parsed[1].rstrip()])
            boxes.append(cur)
    return boxes


def diff_lines(old: list[str], new: list[str]) -> list[str]:
    import difflib
    return [d for d in difflib.unified_diff(old, new, "换版前", "换版后", n=0, lineterm="")][2:]


@dataclass
class Report:
    code: int
    lines: list[str]


def _confirm3_expected(
    old: Run, results: list[str], audit: list[str], box: Box, ref: dict,
) -> tuple[str, list[str], list[str], list[str]]:
    """只用旧日志与换版前的独立回放构造期望值，不从新版实际输出反推预期。"""
    signal, action = box.dates or ("", "")
    nav, ma, pnl = ref["lag_nav"], ref["lag_ma"], ref["recent_compound_return"]
    exits = ref["recent_exit_dates"]
    for day in [signal, action, ref["lag_date"], *exits]:
        if not re.fullmatch(r"\d{8}", day):
            raise ValueError("判定日期格式错误")
        datetime.strptime(day, "%Y%m%d")  # 同时拒绝不存在的日期。
    if not (ref["method_id"] == "shadow_nav_lag6_ma60_closed3_v2"
            and ref["shadow_last_date"] == signal == old.target < action == ref["action_date"]
            and ref["lag_trading_days"] == 6 and ref["ma_window"] == 60
            and ref["recent_closed_count"] == len(exits) == 3 and ref["lag_date"] < signal
            and exits[0] < exits[1] < exits[2] <= signal
            and all(math.isfinite(v) for v in (nav, ma, pnl)) and 0 < nav < ma and -1 <= pnl <= 0
            and ref["signals_agree"] is True and ref["ma_allowed"] is False and ref["allowed"] is False):
        raise ValueError("回放方法、日期、样本或判定不符合本次迁移条件")
    prefix = f"EQUITY_CURVE_STOP {action} 停手："
    legacy = (f"{prefix}影子净值{ref['lag_date']}={nav:.4f}，低于其60日均线{ma:.4f}，"
              "方案甲停手：A/C/E/D今日都不开新仓")
    reason = (f"滞后6日净值{nav:.4f}低于60日均线{ma:.4f}，影子账近三笔已平仓复利{pnl:+.2%}，"
              "两项一致，停手小仓")
    if (old.stop_decision != legacy or ref["reason"] != reason
            or sum("EQUITY_CURVE_STOP " in s for s in results) != 1):
        raise ValueError("旧判定、滞后净值、均线或三笔复利与独立回放不符")
    expected = prefix + reason
    results = [s.replace(legacy, expected) for s in results]

    # 只转换已有 ACE 持仓、D 未启动的旧版说明。逐字保留候选、路径、持仓与最终计划。
    plan = box.lines.copy()
    held_prefix = "┃ ★ 不开新仓：券商仍有策略持仓｜"
    held, = [line[len(held_prefix):] for line in plan if line.startswith(held_prefix)]
    if not re.search(r"[ACE]策略 \d{6}\.", held) or "D策略" in held:
        raise ValueError("没有可比的 ACE 持仓")
    dormant = f"  D策略停止点：已有策略持仓。当前持仓={held}；串行单仓规则优先于其他策略候选判断，不启动新的D盘中监控。"
    suffix = "D 盘中策略还会在交易时段单独看实时首板/炸板/情绪。"
    if audit.count(dormant) != 1 or sum(s.endswith(suffix) for s in audit) != 1:
        raise ValueError("旧版 D 停止点与持仓或审计不符")
    audit = [s.removesuffix(suffix) for s in audit if s != dormant]
    for before, after in (
        ("┃ 当前互斥顺序：①持仓 > ②非D候选/计划(A>C>E) > ③D盘中", "┃ ACE互斥顺序：①已有持仓 > ②候选/计划(A>C>E)"),
        ("┃ 【0】券商仍有本系统策略仓？", "┃ 【0】券商仍有ACE策略仓？"),
        ("┃   ├─ 是 → 不开新仓，确认实际清仓后再等待下一候选 ◄―本次路径",
         "┃   ├─ 是 → ACE不开新仓，确认实际清仓后再等待下一候选 ◄―本次路径"),
    ):
        plan[plan.index(before)] = after
    retired = [
        "┃   ├─ 是 → 按A>C>E取首个计划执行；D全日不扫描、不记录、不下单",
        "┃   └─ 否", "┃        ↓",
        "┃ 【2】D今日能启动吗？（方案甲停手期、M有持仓或开仓计划时不启动）",
        "┃   ├─ 否 → D全日不扫描、不记录、不下单",
        "┃   └─ 能 → 09:30起盘中扫描/记录，满足正式条件才允许开仓",
        "┃        ├─ D已成交 → 写入持仓并回到【0】",
        "┃        └─ D未成交/未触发 → 空仓",
    ]
    i = plan.index(retired[0])
    if plan[i:i + len(retired)] != retired:
        raise ValueError("旧版 D 流程与预期不符")
    plan[i:i + len(retired)] = ["┃   ├─ 是 → 按A>C>E取首个计划执行", "┃   └─ 否 → ACE不开新仓"]
    plan.remove("┃ ④ D盘中兜底：不启动｜券商仍有本系统策略仓")
    return expected, results, audit, plan


def _stop_reason_from_fields(ref: dict) -> str:
    """按 src.equity_curve_stop.confirmed_decision_for_next_action_date 的写法，用判定字段重拼理由文字。"""
    lag, window = ref["lag_trading_days"], ref["ma_window"]
    nav, ma, pnl, count = ref["lag_nav"], ref["lag_ma"], ref["recent_compound_return"], ref["recent_closed_count"]
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in (nav, ma, pnl)):
        raise ValueError("滞后净值、均线或三笔复利不是有效数字")
    ma_text = "滞后%d日净值%.4f%s%d日均线%.4f" % (lag, nav, "不低于" if ref["ma_allowed"] else "低于", window, ma)
    pnl_text = ("影子账近三笔已平仓复利%+.2f%%" % (100 * pnl) if count >= 3
                else "影子账仅平仓%d笔，三笔复利按零处理" % count)
    agree = bool(ref["ma_allowed"]) == bool(pnl > 0)
    if agree is not ref["signals_agree"] or (agree and ref["allowed"] is not ref["ma_allowed"]) \
            or (not agree and ref["allowed"] is not ref["previous_allowed"]):
        raise ValueError("判定字段自相矛盾（两项是否一致、是否允许开仓对不上）")
    state = "正常仓位" if ref["allowed"] else "停手小仓"
    return "，".join((ma_text, pnl_text, "两项一致" if agree else "两项分歧，维持原状态", state))


def _retire_e_expected(
    old: Run, results: list[str], account: list[str], box: Box, ref: dict,
) -> tuple[list[str], str, list[str], list[str], list[str]]:
    """删除 E（2026-12-18）的换版：只用旧日志与换版前的独立回放构造期望值，不从新版实际输出反推预期。

    返回（步骤名单，⑬判定行，结果行，持仓说明行，计划框）。旧最终计划或空仓首选是 E 时无法机械换算，报错转人工。
    """
    signal, action = box.dates or ("", "")
    for day in (signal, action, ref["action_date"], ref["shadow_last_date"]):
        if not re.fullmatch(r"\d{8}", str(day)):
            raise ValueError("判定日期格式错误")
        datetime.strptime(day, "%Y%m%d")  # 同时拒绝不存在的日期。
    if not (ref["method_id"] == "shadow_nav_lag6_ma60_closed3_v2"
            and ref["shadow_last_date"] == signal == old.target < action == ref["action_date"]
            and ref["lag_trading_days"] == 6 and ref["ma_window"] == 60
            and isinstance(ref["allowed"], bool) and isinstance(ref["ma_allowed"], bool)
            and isinstance(ref["previous_allowed"], bool) and isinstance(ref["signals_agree"], bool)
            and isinstance(ref["recent_closed_count"], int) and 0 <= ref["recent_closed_count"] <= 3
            and len(ref["recent_exit_dates"]) == ref["recent_closed_count"]
            and all(str(d) <= signal for d in ref["recent_exit_dates"])):
        raise ValueError("回放方法、日期或判定字段不符合本次迁移条件")
    if ref["reason"] != _stop_reason_from_fields(ref):
        raise ValueError("独立回放的判定理由与判定字段对不上")
    expected = "EQUITY_CURVE_STOP %s %s：%s" % (action, "允许开仓" if ref["allowed"] else "停手", ref["reason"])
    if not old.stop_decision.startswith("EQUITY_CURVE_STOP %s " % action) \
            or sum("EQUITY_CURVE_STOP " in s for s in results) != 1:
        raise ValueError("换版前的⑬判定行缺失或不是同一个操作日")
    results = [s.replace(old.stop_decision, expected) for s in results]

    steps = old.steps_done.copy()
    if steps.count(RETIRED_E_STEP) != 1 or steps.count(RENAMED_M_STEP[0]) != 1 or len(steps) != 14:
        raise ValueError("换版前的步骤名单不是含 E 的 14 步")
    steps.remove(RETIRED_E_STEP)
    steps[steps.index(RENAMED_M_STEP[0])] = RENAMED_M_STEP[1]
    account = [s for s in account if not ACCOUNT_RELATED.search(s)]

    plan = box.lines.copy()
    if any(line.startswith("┃ ★ ") and "策略E" in line for line in plan) \
            or any(line.startswith("┃ 账户空仓时首选：E策略") for line in plan):
        raise ValueError("换版前的最终计划或空仓首选是 E，删除 E 后计划会变，转人工核对")
    retired = [i for i, line in enumerate(plan) if line.startswith("┃ ③ E策略：")]
    if len(retired) != 1:
        raise ValueError("换版前的计划框没有唯一的 E 决策行")
    del plan[retired[0]]
    for before, after, exact in (
        ("┃ ACE互斥顺序：①已有持仓 > ②候选/计划(A>C>E)", "┃ ACE互斥顺序：①已有持仓 > ②候选/计划(A>C)", True),
        ("┃ 【1】今日存在A/C/E正式候选或开仓计划？", "┃ 【1】今日存在A/C正式候选或开仓计划？", True),
        ("┃   ├─ 是 → 按A>C>E取首个计划执行", "┃   ├─ 是 → 按A>C取首个计划执行", False),
    ):
        hits = [i for i, line in enumerate(plan) if (line == before if exact else line.startswith(before))]
        if len(hits) != 1:
            raise ValueError("换版前的计划框缺少：%s" % before)
        plan[hits[0]] = after + plan[hits[0]][len(before):]
    plan = [line.replace("A/C/E均无开仓计划", "A/C均无开仓计划") if line.startswith("┃ ★ ") else line
            for line in plan]
    if any("A>C>E" in line or "A/C/E" in line for line in plan):
        raise ValueError("换版前的计划框还有没换算的 A/C/E 写法")
    return steps, expected, results, account, plan


def load_open_days(path: Path = TRADE_CALENDAR) -> dict[str, bool]:
    """交易日历：YYYYMMDD → 是否开市。读不了返回空表，调用方按钟点判断（和 2026-12-19 之前一样）。"""
    try:
        with path.open(encoding="utf-8-sig", newline="") as f:
            return {row["cal_date"]: row["is_open"].strip() == "1" for row in csv.DictReader(f) if row.get("cal_date")}
    except (OSError, KeyError, ValueError, AttributeError):
        return {}


def _day(qmt_time: str) -> str:
    return qmt_time[:10].replace("-", "")


def _code_part(release: str) -> str:
    """发布号“YYYYMMDDHHMM-代码摘要”里的代码摘要；同一份代码回归时和部署时时间戳不同、摘要相同。"""
    return release.split("-", 1)[1] if "-" in release else ""


_M_PREFIX = "  [run_strategy_m_signal.py] "


def _m_snapshot(entries: list[Entry], run: Run, action: str) -> tuple[dict, dict]:
    """只用本轮实盘日志，取 M 脚本成功后的首份提交。只在内存拼片，不接触注册表。"""
    from qmt_native_phase0.qn_state_sink import DictRegistry, STATE_LINE, StateSink

    lines = [e for e in entries if run.start_seq < e.seq < run.end_seq]
    starts = [e for e in lines if (p := log_msg(e.payload)) and p[1] ==
              "执行: python -u -B /A_System/scripts/run_strategy_m_signal.py --signal-date " + run.target]
    ends = [e for e in lines if (p := log_msg(e.payload)) and p[1].startswith("run_strategy_m_signal.py 完成，")]
    if len(starts) != 1 or len(ends) != 1 or starts[0].seq >= ends[0].seq:
        raise ValueError("无法唯一定位本轮 M 执行")
    begin, end = (log_msg(e.payload)[0] for e in (starts[0], ends[0]))
    sink = StateSink(DictRegistry())
    for e in entries:
        if e.seq <= starts[0].seq:
            continue
        if STARTED.match(e.payload) or ((p := log_msg(e.payload)) and RUN_START.match(p[1])):
            break
        if not e.payload.startswith("[A_SYSTEM_STATE live] "):
            continue
        raw = e.payload.encode("ascii")
        m = STATE_LINE.fullmatch(raw)
        if not m:
            raise ValueError("状态行不完整")
        if not m[7]:
            if sink.feed(raw):
                raise ValueError("快照片段损坏")
            continue
        if e.seq <= ends[0].seq:
            continue
        manifest = sink._manifest(m[7].decode("ascii"))  # 已验证提交指针和清单摘要
        if not manifest or not end <= manifest["saved_at"] <= e.qmt_time:
            raise ValueError("快照未提交或时间不符")

        def record(filename: str, key: str) -> dict:
            bid, _, size, _ = manifest["files"]["reports/strategy_m/" + filename]
            packed = sink._get_blob("B_" + bid)
            if not packed:
                raise ValueError("缺本轮 M 文件")
            body = zlib.decompress(base64.b64decode(packed, validate=True))
            if len(body) != size or hashlib.sha256(body).hexdigest()[:32] != bid:
                raise ValueError("M 文件校验失败")
            obj = json.loads(body)
            rows = [row for row in obj[key] if row["signal_date"] == run.target]
            if obj["strategy_leg"] != "M" or len(rows) != 1 or rows[0]["strategy_leg"] != "M":
                raise ValueError("M 日期或策略不唯一")
            return rows[0]

        signal = record("m_signals_recent.json", "signals")
        result = record("m_signal_runs_recent.json", "runs")
        diag = signal["diagnostics"]
        if not (begin <= result["started_at"] <= result["generated_at"] <= end
                and signal["generated_at"] == result["generated_at"]
                and signal["planned_buy_date"] == action
                and signal["status"] == result["status"] == "NO_CANDIDATE"
                and signal["candidates"] == [] and result["candidates"] == 0
                and signal["m_version"] == result["m_version"] == diag["version"]
                and diag["mood"] == result["mood"] and math.isfinite(diag["mood"])
                and diag["n20_limit_up"] == result["n20_limit_up"]
                and type(diag["n20_limit_up"]) is int and diag["n20_limit_up"] >= 0
                and isinstance(diag["mood_ok"], bool) and isinstance(diag["n20_ok"], bool)
                and isinstance(diag["rejects"], dict)):
            raise ValueError("M 信号与运行记录不符或存在候选")
        summary = "M 20cm强势接力：已计算｜昨日涨停今日平均%.2f%%｜20cm涨停%d只｜候选0只" % (
            diag["mood"] * 100, diag["n20_limit_up"])
        if [x.payload for x in lines if x.payload.startswith("┃ ③ M ")] != ["┃ ③ " + summary]:
            raise ValueError("M 汇总缺失或不符")
        del signal["generated_at"], result["generated_at"], result["started_at"]
        return signal, result
    raise ValueError("未找到本轮 M 已提交快照")


def _verify_missing_m(entries: list[Entry], old: Run, new: Run, action: str,
                      left: list[str], right: list[str]) -> bool:
    """仅补证单侧整对缺失的零候选日志。保留原文，其他行（含顺序）必须严格一致。"""
    if old.steps_total != 13 or new.steps_total != 13:
        return False
    short, full = sorted((left, right), key=len)
    if len(full) != len(short) + 2 or any(_M_PREFIX in x for x in short):
        return False
    if len(full) < 4 or not full[-4].startswith("A/C候选分布：") or not STOP_DECISION.search(full[-1]):
        return False
    if full[:-3] + full[-1:] != short or not all(x.startswith(_M_PREFIX) for x in full[-3:-1]):
        return False
    first = _m_snapshot(entries, old, action)
    second = _m_snapshot(entries, new, action)
    if json.dumps(first, sort_keys=True, allow_nan=False) != json.dumps(second, sort_keys=True, allow_nan=False):
        return False
    d = first[0]["diagnostics"]
    summary = "M 信号 %s：昨日涨停今日平均 %.2f%%，20cm 涨停 %d 只，候选 0 只" % (
        old.target, d["mood"] * 100, d["n20_limit_up"])
    detail = json.dumps({k: d[k] for k in ("rejects", "mood_ok", "n20_ok")}, ensure_ascii=False)
    return full[-3:-1] == [_M_PREFIX + summary, _M_PREFIX + detail]


def check(entries: list[Entry], release: str | None = None, *,
          confirm3_reference: dict | None = None, retire_e_reference: dict | None = None,
          open_days: dict[str, bool] | None = None) -> Report:
    out: list[str] = []
    if open_days is None:
        open_days = load_open_days()
    all_starts = [(e, STARTED.match(e.payload)) for e in entries if STARTED.match(e.payload)]
    starts = [s for s in all_starts if s[1].group(2) == release] if release else all_starts
    if not starts:
        if release:
            same_code = [(e.qmt_time, m.group(2)) for e, m in all_starts
                         if _code_part(release) and _code_part(m.group(2)) == _code_part(release)]
            if same_code:  # 2026-12-19：把回归时的时间戳当成发布号，空等了 20 分钟
                return Report(4, ["没有发布号 %s 的启动行，但 %s 启动了代码摘要相同的 %s" % ((release,) + same_code[-1]),
                                  "发布号很可能写错了（回归时的时间戳和部署时的发布号不同），"
                                  "用实盘策略文件第 2 行的 release 再核对一次",
                                  "结论：发布号对不上，没有核对"])
            lines = ["还没看到发布号 %s 的启动行（[A_SYSTEM] started: …）" % release]
            if all_starts:  # 新版本刚启动、日志副本还没同步过来时会这样，等下一次复制
                lines.append("  日志里最近一次启动：%s release %s" % (all_starts[-1][0].qmt_time, all_starts[-1][1].group(2)))
            return Report(3, lines + ["结论：还没出结果（等：新版本启动）"])
        return Report(4, ["日志里没有找到启动行（[A_SYSTEM] started: …）"])
    start, sm = starts[-1]
    mode, rel = sm.group(1), sm.group(2)
    after = [e for e in entries if e.seq > start.seq]
    next_start = next((e for e in after if STARTED.match(e.payload)), None)
    if next_start is not None:  # 只看这次启动到下一次启动之间
        after = [e for e in after if e.seq < next_start.seq]
    fails: list[str] = []
    pending: list[str] = []
    out.append("换版核对：release %s，%s 以%s模式启动" % (rel, start.qmt_time, "实盘" if mode == "live" else mode))
    if mode != "live":
        fails.append("不是实盘模式（mode=%s）" % mode)

    def first(pattern: str) -> Entry | None:
        return next((e for e in after if pattern in e.payload), None)

    for label, pattern in (("交易恢复门禁通过", "✅ 交易恢复门禁通过"),
                           ("推送“✅ 程序与账户已恢复正常”", "已推送 [connection] ✅ 程序与账户已恢复正常")):
        hit = first(pattern)
        if hit:
            out.append("  ✅ %s（%s）" % (label, (log_msg(hit.payload) or (hit.qmt_time, ""))[0]))
        else:
            out.append("  … 还没看到：%s" % label)
            pending.append(label)
    tracebacks = [e for e in after if "Traceback" in e.payload]
    if tracebacks:
        fails.append("启动后有 %d 处 Traceback" % len(tracebacks))
        out.append("  ❌ 启动后有 %d 处 Traceback（第一处 %s）" % (len(tracebacks), tracebacks[0].qmt_time))
    else:
        out.append("  ✅ 启动后没有 Traceback")

    states = [(e.qmt_time, m.group(1)) for e in after
              if (m := re.match(r"^\[A_SYSTEM\] \S+ trade account status: m_strStatus=(\S+)", e.payload))]
    if states and states[-1][1] != "登录成功":
        latest_day = _day(entries[-1].qmt_time)  # 状态只在变化时打印，按日志最新一行的日期判断现在是不是交易日
        if open_days.get(latest_day) is False:
            out.append("  … 最新交易账户状态：%s %s（%s 非交易日，券商常做维护，等恢复登录成功再判）"
                       % (states[-1] + (latest_day,)))
            pending.append("交易账户恢复登录成功")
        else:
            out.append("  ❌ 最新交易账户状态：%s %s" % states[-1])
            fails.append("交易账户未恢复")
    elif any(state == "登录失败" for _, state in states):
        out.append("  ⚠️ 期间出现交易登录失败，最近一次登录成功 %s" % states[-1][0])

    runs = find_runs(entries)
    new_runs = [r for r in runs if r.start_seq > start.seq and (next_start is None or r.start_seq < next_start.seq)]
    if not new_runs:
        out.append("  … 启动后还没开始补跑收盘流水线")
        return _finish(out, fails, pending + ["补跑收盘流水线"])
    target = new_runs[0].target
    new_done = [r for r in new_runs if r.target == target and r.complete]
    failed = [r for r in new_runs if r.target == target and r.stopped]
    for r in failed:
        out.append("  ⚠️ 补跑 %s 起的一次停止（%d/%d 步），之后按规则重试" % (r.start_time, len(r.steps_done), r.steps_total))
    if not new_done:
        last = new_runs[-1]
        if last.thread_ended and not last.complete:
            fails.append("补跑的收盘流水线没有完成就结束了")
            out.append("  ❌ 补跑的收盘流水线（目标日 %s）没有完成就结束（%d/%d 步）" % (
                target, len(last.steps_done), last.steps_total))
            return _finish(out, fails, pending)
        out.append("  … 补跑的收盘流水线（目标日 %s）还在跑：已完成 %d/%s 步" % (
            target, len(last.steps_done), last.steps_total or "?"))
        return _finish(out, fails, pending + ["补跑收盘流水线"])
    new = new_done[0]
    out.append("  ✅ 补跑收盘流水线 目标日 %s：%d/%d 步完成（%s–%s）" % (
        target, len(new.steps_done), new.steps_total, new.start_time[11:], new.end_time[11:] or "?"))

    old_done = [r for r in runs if r.target == target and r.complete and r.start_seq < start.seq]
    if not old_done:
        if any(r.target == target and r.start_seq < start.seq for r in runs):
            out.append("  ❌ 换版前目标日 %s 的流水线没跑完（被这次重启打断或失败），没有可比的基准；"
                       "以后在⑬完成后再换版" % target)
            return Report(4 if not fails else 1, out + ["结论：没有可比的基准，无法比对"])
        out.append("  ❌ 找不到换版前目标日 %s 完成的那次流水线：把那天的 QMT 日志也复制过来再核对" % target)
        return Report(4 if not fails else 1, out + ["结论：缺换版前的日志，无法比对"])
    old = old_done[-1]
    old_rel = ""
    for e, m in [(e, STARTED.match(e.payload)) for e in entries if e.seq < old.start_seq]:
        if m:
            old_rel = m.group(2)
    out.append("对比换版前那次（%s 开始%s）：" % (old.start_time, "，release %s" % old_rel if old_rel else ""))
    def split(lines: list[str]) -> tuple[list[str], list[str], list[str]]:
        strict = [x for x in lines if not ACCOUNT_RELATED.search(x) and not FEATURE_ROWS.search(x)]
        return strict, [x for x in lines if ACCOUNT_RELATED.search(x)], [x for x in lines if FEATURE_ROWS.search(x)]

    old_res, old_res_acct, _ = split(old.results)
    new_res, new_res_acct, _ = split(new.results)
    old_blk, old_blk_acct, old_rows = split(old.block)
    new_blk, new_blk_acct, new_rows = split(new.block)
    boxes = find_boxes(entries)
    dates = None
    old_box = next((b for b in reversed(boxes) if b.seq < start.seq and b.dates and b.dates[0] == target), None)
    if old_box:
        dates = old_box.dates
    new_box = next((b for b in boxes if new.end_seq is not None and b.seq > new.end_seq
                    and (next_start is None or b.seq < next_start.seq)), None)
    start_open = open_days.get(_day(start.qmt_time))  # None：日历没有这一天或读不了
    if start_open is None:
        out.append("  ⚠️ 交易日历里没有 %s，按钟点判断是否盘中" % _day(start.qmt_time))
    intraday = start_open is not False and "09:15:00" <= start.qmt_time[11:19] < "15:00:00"
    expected_box = old_box.lines if old_box else []
    expected_stop = old.stop_decision
    expected_steps = old.steps_done
    old_account = old_res_acct + old_blk_acct
    new_account = new_res_acct + new_blk_acct
    if confirm3_reference is not None and retire_e_reference is not None:
        return _finish(out, fails + ["两种迁移核对不能同时使用"], pending)
    if retire_e_reference is not None:
        if not release or not old_rel or old_rel == rel or intraday or not old_box:
            return _finish(out, fails + ["迁移核对需要不同的新旧发布号、盘后基准和完整计划框（%s）" % _migration_blockers(
                release, old_rel, rel, intraday, old_box, target)], pending)
        try:
            expected_steps, expected_stop, old_res, old_account, expected_box = _retire_e_expected(
                old, old_res, old_account, old_box, retire_e_reference)
        except (KeyError, ValueError, TypeError, IndexError, OverflowError) as exc:
            return _finish(out, fails + ["删除E迁移基准校验失败：%s" % exc], pending)
        out.append("  按已批准的迁移核对：去掉 E 信号一步和 E 说明行、计划框按 A>C、⑬用独立回放判定，其他结果逐行比较。")
        out.append("  原判定：" + old.stop_decision)
        leftover = [x for x in new_account + new.steps_done if ACCOUNT_RELATED.search(x) or x == RETIRED_E_STEP]
        if leftover:
            fails.append("新版本还在输出 E")
            out.append("  ❌ 新版本还在输出 E：" + "；".join(x[:80] for x in leftover[:3]))
    if confirm3_reference is not None:
        if not release or not old_rel or old_rel == rel or intraday or not old_box:
            return _finish(out, fails + ["迁移核对需要不同的新旧发布号、盘后基准和完整计划框（%s）" % _migration_blockers(
                release, old_rel, rel, intraday, old_box, target)], pending)
        try:
            expected_stop, old_res, old_blk, expected_box = _confirm3_expected(
                old, old_res, old_blk, old_box, confirm3_reference)
        except (KeyError, ValueError, TypeError, IndexError, OverflowError) as exc:
            return _finish(out, fails + ["三笔确认迁移基准校验失败：%s" % exc], pending)
        out.append("  按已批准的迁移核对：新增三笔确认、移除未启动的 D，其他结果逐行比较。")
        out.append("  原判定：" + old.stop_decision)
    m_verified = False
    if (old.steps_total == new.steps_total == 13 and not any(_M_PREFIX in x for x in old_res + new_res)
            and RENAMED_M_STEP[1] in old.steps_done):
        fails.append("双方均缺 M 结果行")
        out.append("  ❌ 双方均缺 M 结果行，不能相互印证")
    if old_res != new_res and dates and not intraday and not (retire_e_reference or confirm3_reference):
        try:
            m_verified = _verify_missing_m(entries, old, new, dates[1], old_res, new_res)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError, zlib.error) as exc:
            # 不打印可能含账户信息的快照内容；证据缺损，仍按原始差异判失败。
            out.append("  ⚠️ M 快照补证失败（%s），保留原始差异" % type(exc).__name__)
    for label, a, b in (("%d 步名单" % len(expected_steps), expected_steps, new.steps_done),
                        ("⑬停手判定", [expected_stop], [new.stop_decision]),
                        ("各步结果行", old_res, new_res),
                        ("候选产物统计（信号就绪审计到明日因子检查）", old_blk, new_blk)):
        if not a or a == [""]:
            fails.append("换版前缺%s" % label)
            out.append("  ❌ %s：换版前那次没有这一项" % label)
        elif label == "各步结果行" and m_verified:
            side = "换版前" if len(a) < len(b) else "换版后"
            out.append("  ✅ 各步结果核对通过：%s缺两行 M 日志，双侧实盘快照、运行记录、候选汇总和两行复算一致（无候选），其余结果逐行一致" % side)
        elif a == b:
            shown = "：%s" % a[0] if label == "⑬停手判定" else "（%d 行）" % len(a)
            out.append("  ✅ %s 一致%s" % (label, shown))
        else:
            fails.append("%s不一致" % label)
            out.append("  ❌ %s 不一致：" % label)
            out.extend("      " + d for d in diff_lines(a, b)[:40])

    notes: list[str] = []
    if old_account != new_account:
        notes.append("  ⚠️ 和持仓有关的说明行不同（换版前后持仓或运行方式不同时正常；结论看下面的计划框）：")
        notes.extend("      " + d for d in diff_lines(old_account, new_account)[:20])
    if old_rows != new_rows:
        notes.append("  ℹ️ 特征表行数不同（重启后只补最近几天）：%s" % "；".join(
            "%s → %s" % (a.split(", 行数: ")[-1], b.split(", 行数: ")[-1]) for a, b in zip(old_rows, new_rows)))
    if old.broadcast and not new.broadcast:
        notes.append("  ℹ️ 换版前那次是正常收盘，打印了明日候选播报（%d 行）；补跑时账户门禁未过，不打印" % len(old.broadcast))
    elif old.broadcast != new.broadcast:
        notes.append("  ⚠️ 明日候选播报不同：")
        notes.extend("      " + d for d in diff_lines(old.broadcast, new.broadcast)[:20])

    if old_box is None:
        if not intraday:
            out.append("  ❌ 换版前缺信号日 %s 的计划框，无法核实最终计划" % target)
            if not fails:
                return Report(4, out + ["结论：没有可比的计划框，无法比对"])
        else:
            out.append("  ⚠️ 盘中换版前没有信号日 %s 的计划框，计划框不比对" % target)
    elif new_box is None:
        out.append("  … 补跑后的第一个计划框还没打印（每 30 分钟一次）")
        pending.append("补跑后的计划框")
    elif intraday:
        out.append("  ⚠️ 盘中换版，计划框随成交变化，只列出不比对（换版前 %s / 换版后 %s）" % (old_box.time, new_box.time))
    elif new_box.dates == dates and expected_box == new_box.lines:
        out.append("  ✅ 计划框一致（信号日 %s，操作日 %s；换版前 %s / 换版后 %s，%d 行）" % (
            dates[0], dates[1], old_box.time[11:], new_box.time[11:], len(new_box.lines)))
    else:
        fails.append("计划框不一致")
        out.append("  ❌ 计划框不一致（换版前 %s / 换版后 %s）：" % (old_box.time, new_box.time))
        out.extend("      " + d for d in diff_lines(expected_box, new_box.lines)[:40])

    out.extend(notes)
    until = new_box.seq if new_box is not None else None
    errors = [log_msg(e.payload) for e in after if (until is None or e.seq < until)
              and (log_msg(e.payload) or ("", ""))[1].startswith("ERROR |")]
    if errors:
        out.append("启动到补跑后第一个计划框之间的 ERROR 行（%d 行，看一眼是否和换版有关）：" % len(errors))
        out.extend("  %s %s" % (ts[11:], msg[:160]) for ts, msg in errors[:20])
    report = _finish(out, fails, pending)
    if confirm3_reference is not None and report.code == 0:
        report.lines[-1] = "结论：✅ 通过，三笔确认与独立回放一致，D 已移除，其余核对项一致"
    if retire_e_reference is not None and report.code == 0:
        report.lines[-1] = "结论：✅ 通过，E 已移除，⑬判定与独立回放一致，其余核对项一致"
    return report


def _migration_blockers(release, old_rel, rel, intraday, old_box, target) -> str:
    reasons = []
    if not release:
        reasons.append("没有指定 --release")
    if not old_rel:
        reasons.append("换版前那次找不到发布号")
    elif old_rel == rel:
        reasons.append("新旧发布号相同")
    if intraday:
        reasons.append("交易日盘中启动")
    if not old_box:
        reasons.append("换版前缺信号日 %s 的计划框" % target)
    return "；".join(reasons)


def _finish(out: list[str], fails: list[str], pending: list[str]) -> Report:
    if fails:
        return Report(1, out + ["结论：❌ 不通过（%s）" % "；".join(fails)])
    if pending:
        return Report(3, out + ["结论：还没出结果（等：%s）" % "、".join(pending)])
    return Report(0, out + ["结论：✅ 通过，换版前后一致"])


def default_logs(log_dir: Path) -> list[Path]:
    return sorted(log_dir.glob("XtClient_FormulaOutput_*.log"))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="QMT 换版核对：补跑的收盘流水线和换版前逐项对比（只读日志副本）")
    ap.add_argument("--logs", nargs="+", type=Path, help="QMT 日志文件（默认 reports/qmt_native/ 下全部）")
    ap.add_argument("--release", help="核对这个发布号的那次启动（默认最近一次）")
    ap.add_argument("--watch", type=int, default=0, metavar="分钟", help="还没出结果时每 60 秒重读，最多等这么多分钟")
    ap.add_argument("--confirm3-reference", type=Path, help="含 D 旧版迁移时，提供换版前独立重算的三笔确认判定 JSON")
    ap.add_argument("--retire-e-reference", type=Path, help="删除 E 的换版时，提供换版前用新代码独立重算的⑬判定 JSON")
    args = ap.parse_args(argv)
    references = {}
    for name, path in (("confirm3", args.confirm3_reference), ("retire_e", args.retire_e_reference)):
        if not path:
            continue
        if not args.release:
            ap.error("--%s-reference 必须同时指定 --release" % name.replace("_", "-"))
        try:
            references[name] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            ap.error("无法读取独立回放判定：%s" % exc)
        if not isinstance(references[name], dict):
            ap.error("独立回放判定应为 JSON 对象")
    if len(references) > 1:
        ap.error("--confirm3-reference 和 --retire-e-reference 不能同时使用")
    deadline = time.time() + args.watch * 60
    while True:
        paths = args.logs or default_logs(DEFAULT_LOG_DIR)
        if not paths:
            print("没有日志文件：先按切换上线手册附录把 QMT 日志复制到 reports/qmt_native/")
            return 4
        report = check(read_entries(list(paths)), args.release, confirm3_reference=references.get("confirm3"),
                       retire_e_reference=references.get("retire_e"))
        if report.code != 3 or time.time() >= deadline:
            print("\n".join(report.lines))
            return report.code
        time.sleep(60)


if __name__ == "__main__":
    sys.exit(main())
