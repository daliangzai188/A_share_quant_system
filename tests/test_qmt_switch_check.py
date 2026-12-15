"""QMT 换版核对（tools/qmt_switch_check.py，2026-11-26）：换版后补跑的收盘流水线和换版前逐项对比。"""
from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from tools import qmt_switch_check as qsc

REQ = "0C:\\QMT\\GJQMT\\python\\A_SYSTEM_QMT_INNER.py_000300279"
OTHER = "0C:\\QMT\\GJQMT\\python\\OTHER_STRATEGY.py_000000001"


def head(t: str, payload: str, reqid: str = REQ) -> str:
    return "%s,123 [INFO] [0x0000138c] reqid = %s, output = %s" % (t, reqid, payload)


def log(t: str, msg: str) -> str:
    return head(t, "[A_SYSTEM_LOG] %s | %s" % (t, msg))


def box(t: str, signal: str, action: str, e_line: str = "③ E策略：无候选") -> list[str]:
    return [log(t, "┃━━━━━━━━━━━━ 决策优先级流程图 ━━━━━━━━━━━━"),
            "┃ 信号日：%s；操作日：%s" % (signal, action),
            "┃ ACE互斥顺序：①已有持仓 > ②候选/计划(A>C>E)",
            "┃ ① A主策略：不触发（当前有持仓）｜候选 301066.SZ 万事利",
            "┃ %s" % e_line]


def run(day: str, start: str, target: str, *, normal: bool, stop: str = "停手", funnel: str = "当日 44 -> 44",
        m_count: int = 0, rows: int = 18, e_reason: str = "今日已有正式候选/开仓计划", fail_at: int = 0) -> list[str]:
    """一次收盘流水线的日志：normal=True 是正常收盘（打印明日候选播报），False 是换版后补跑。"""
    h, m = int(start[:2]), int(start[3:5])

    def t(sec: int) -> str:
        total = h * 3600 + m * 60 + sec
        return "%s %02d:%02d:%02d" % (day, total // 3600 % 24, total // 60 % 60, total % 60)

    out = [log(t(0), "===== 收盘流水线（目标日期 %s）=====" % target)]
    results = {1: "采集结果：✅ %s raw日线=5573行，每日基本面=5573行，涨停池=51行" % target,
               6: "A/C策略状态：✅ 符合开仓条件，计划单=1，选中=301066.SZ 万事利",
               7: "  E策略：信号日期 %s，正式信号=未生成；优先级结论=账户有未平仓头寸，E不触发" % target}
    for step in range(1, 15):
        if fail_at and step == fail_at:
            out.append(log(t(step * 10), "ERROR | ❌ 第%d步 仍然失败，本次收盘流水线停止；不生成计划单" % step))
            out.append(log(t(step * 10 + 1), "收盘/采集流水线线程结束：测试"))
            return out
        out.append(log(t(step * 10), "收盘流水线进度：%d/14 第%d步 完成（用时%d秒）" % (step, step, step)))
        out[-1] = out[-1].replace("完成（用时%d秒）" % step, "完成")
        out.append(log(t(step * 10 + 1), "%s.py 完成，用时%d秒" % (step, step + (0 if normal else 7))))
        if step in results:
            out.append(log(t(step * 10 + 2), results[step]))
        if step == 8:
            out.append(log(t(step * 10 + 2), "  [run_strategy_m_signal.py] M 信号 %s：20cm 涨停 29 只，候选 %d 只"
                           % (target, m_count)))
        if step == 14:
            out.append(log(t(step * 10 + 2), "  [update_equity_curve_stop.py] EQUITY_CURVE_STOP 20261126 %s：影子净值低于60日均线"
                           % stop))
    out.append(log(t(150), "┃━━━━━━━━━━ 收盘流水线候选产物统计 ━━━━━━━━━━"))
    if normal:
        out += [log(t(150), "=" * 60), log(t(150), "【明日候选】2026-11-26  信号日期：%s" % target),
                log(t(150), "=" * 60), log(t(150), "[开仓计划推送] 已推送 收盘:📋 明日开仓计划")]
        out.append(log(t(150), "notify: 已推送 [daily_summary] 📋 收盘候选统计 %s" % target))
    out += [log(t(151), "----- 信号就绪审计：%s -----" % target),
            log(t(151), "  市场环境：market_sentiment=neutral  全市场涨停=51  跌停=69"),
            log(t(151), "动态市场情绪 特征已加载: /A_System/data/processed/live_market_emotion_features.csv, 行数: %d" % rows),
            log(t(151), "    A主策略 | 1_universe_filters | %s，剔除 0" % funnel),
            log(t(151), "✅ [账户] ***03 总资产14.92万 | 持仓：策略=C"),  # 账户心跳插进来，不属于流水线
            log(t(151), "  E策略：%s" % e_reason),
            log(t(151), "  漏斗统计：A候选1 C候选0 C过滤0 最终选中1 计划单1"),
            log(t(152), "----- 信号就绪审计结束 -----"),
            log(t(152), "  ✅ raw日线: rows=5573 file=%s.csv" % target),
            log(t(152), "----- 明日开盘因子就绪检查结束 -----")]
    if normal:
        out.append(log(t(152), "===== 收盘流水线完成 ====="))
    else:
        out.append(log(t(152), "离线数据维护完成：%s 数据/影子停手判定已更新；账户未验证" % target))
    out.append(log(t(153), "收盘/采集流水线线程结束：测试"))
    return out


def switch(day: str, t: str, mode: str = "live", release: str = "202611260107-new") -> list[str]:
    return [head("%s %s" % (day, t), "[A_SYSTEM] started: mode=%s release=%s" % (mode, release)),
            log("%s %s" % (day, t), "✅ 交易恢复门禁通过：待恢复0笔"),
            log("%s %s" % (day, t), "notify: 已推送 [connection] ✅ 程序与账户已恢复正常")]


class SwitchCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, name: str, lines: list[str]) -> Path:
        p = self.dir / name
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return p

    def check(self, day1: list[str], day2: list[str] | None = None, release: str | None = None) -> qsc.Report:
        paths = [self.write("XtClient_FormulaOutput_20261125.log", day1)]
        if day2 is not None:
            paths.append(self.write("XtClient_FormulaOutput_20261126.log", day2))
        return qsc.check(qsc.read_entries(paths), release)

    def night(self, *, new_kwargs: dict | None = None, new_box: list[str] | None = None, mode: str = "live",
              extra_after: list[str] | None = None) -> qsc.Report:
        """11-25 15:10 正常收盘 → 11-26 03:47 换版 → 补跑 → 04:17 计划框（和 2026-11-26 实际的那次同构）。"""
        old = [head("2026-11-25 15:00:00", "[A_SYSTEM] started: mode=live release=202611242025-old")]
        old += run("2026-11-25", "15:10", "20261125", normal=True, rows=30,
                   e_reason="组合状态机。原因：今日已有A正式候选 301066.SZ 万事利")
        old += box("2026-11-25 03:41:15", "20261125", "20261126")
        new = switch("2026-11-26", "03:47:41", mode=mode) + (extra_after or [])
        new += run("2026-11-26", "03:47", "20261125", normal=False, **(new_kwargs or {}))
        new += new_box if new_box is not None else box("2026-11-26 04:17:44", "20261125", "20261126")
        return self.check(old, new)

    def test_identical_night_switch_passes_and_notes_expected_differences(self) -> None:
        r = self.night()
        text = "\n".join(r.lines)
        self.assertEqual(r.code, 0, text)
        self.assertIn("✅ ⑬停手判定 一致", text)
        self.assertIn("✅ 计划框一致", text)
        # 运行方式不同带来的差异只提示：E 不触发原因措辞、特征表行数、正常收盘才有的明日候选播报
        self.assertIn("⚠️ 和持仓有关的说明行不同", text)
        self.assertIn("ℹ️ 特征表行数不同（重启后只补最近几天）：30 → 18", text)
        self.assertIn("ℹ️ 换版前那次是正常收盘", text)

    def test_stop_decision_difference_fails(self) -> None:
        r = self.night(new_kwargs={"stop": "恢复开仓"})
        self.assertEqual(r.code, 1)
        self.assertIn("⑬停手判定不一致", r.lines[-1])

    def test_funnel_difference_fails(self) -> None:
        r = self.night(new_kwargs={"funnel": "当日 44 -> 43"})
        self.assertEqual(r.code, 1)
        self.assertIn("候选产物统计", r.lines[-1])

    def test_m_signal_difference_fails(self) -> None:
        r = self.night(new_kwargs={"m_count": 1})
        self.assertEqual(r.code, 1)
        self.assertIn("各步结果行不一致", r.lines[-1])

    def test_plan_box_difference_fails(self) -> None:
        r = self.night(new_box=box("2026-11-26 04:17:44", "20261125", "20261126", e_line="③ E策略：有候选"))
        self.assertEqual(r.code, 1)
        self.assertIn("计划框不一致", r.lines[-1])

    def test_traceback_after_start_fails(self) -> None:
        r = self.night(extra_after=[head("2026-11-26 03:47:42", "Traceback (most recent call last):")])
        self.assertEqual(r.code, 1)
        self.assertIn("Traceback", r.lines[-1])

    def test_shadow_mode_fails(self) -> None:
        r = self.night(mode="shadow")
        self.assertEqual(r.code, 1)
        self.assertIn("不是实盘模式", r.lines[-1])

    def test_rerun_stopped_fails(self) -> None:
        r = self.night(new_kwargs={"fail_at": 2}, new_box=[])
        self.assertEqual(r.code, 1)
        self.assertIn("没有完成就结束", r.lines[-1])

    def test_rerun_still_running_is_pending(self) -> None:
        old = run("2026-11-25", "15:10", "20261125", normal=True)
        new = switch("2026-11-26", "03:47:41") + run("2026-11-26", "03:47", "20261125", normal=False)[:12]
        r = self.check(old, new)
        self.assertEqual(r.code, 3)
        self.assertIn("还在跑", "\n".join(r.lines))

    def test_waits_for_first_plan_box_after_rerun(self) -> None:
        r = self.night(new_box=[])
        self.assertEqual(r.code, 3)
        self.assertIn("补跑后的计划框", r.lines[-1])

    def test_missing_pre_switch_log_is_reported(self) -> None:
        new = switch("2026-11-26", "03:47:41") + run("2026-11-26", "03:47", "20261125", normal=False)
        r = self.check([], new)
        self.assertEqual(r.code, 4)
        self.assertIn("把那天的 QMT 日志也复制过来", "\n".join(r.lines))

    def test_intraday_switch_lists_box_without_comparing(self) -> None:
        old = run("2026-11-25", "15:10", "20261125", normal=True) + box("2026-11-26 09:55:04", "20261125", "20261126")
        new = switch("2026-11-26", "12:11:30") + run("2026-11-26", "12:11", "20261125", normal=False)
        new += box("2026-11-26 12:42:00", "20261125", "20261126", e_line="③ E策略：已有持仓")
        r = self.check(old + new)
        self.assertEqual(r.code, 0, "\n".join(r.lines))
        self.assertIn("盘中换版", "\n".join(r.lines))

    def test_other_strategies_lines_are_ignored(self) -> None:
        noise = [head("2026-11-26 03:50:00", "[A_SYSTEM_LOG] 2026-11-26 03:50:00 | EQUITY_CURVE_STOP 20261126 恢复开仓",
                      reqid=OTHER)]
        r = self.night(extra_after=noise)
        self.assertEqual(r.code, 0, "\n".join(r.lines))

    def test_release_argument_waits_until_that_start_appears(self) -> None:
        old = [head("2026-11-25 15:00:00", "[A_SYSTEM] started: mode=live release=202611242025-old")]
        old += run("2026-11-25", "15:10", "20261125", normal=True)
        r = self.check(old, release="202611260107-new")  # 新版本的启动行还没同步过来
        self.assertEqual(r.code, 3)
        self.assertIn("新版本启动", r.lines[-1])
        new = switch("2026-11-26", "03:47:41") + run("2026-11-26", "03:47", "20261125", normal=False)
        new += switch("2026-11-26", "05:00:00", release="202611260500-later")
        r2 = self.check(old, new, release="202611260107-new")  # 指定发布号时核对那一次，不受后面的启动影响
        self.assertIn("release 202611260107-new", r2.lines[0])
        self.assertIn("✅ 补跑收盘流水线", "\n".join(r2.lines))

    def test_pre_switch_run_interrupted_by_restart_has_no_baseline(self) -> None:
        old = run("2026-11-26", "15:10", "20261126", normal=True)[:9]  # 15:10 的流水线跑到一半就换版重启
        new = switch("2026-11-26", "15:12:00") + run("2026-11-26", "15:13", "20261126", normal=False)
        r = self.check(old + new)
        self.assertEqual(r.code, 4)
        self.assertIn("被这次重启打断", "\n".join(r.lines))

    def test_main_prints_report_and_returns_code(self) -> None:
        path = self.write("XtClient_FormulaOutput_20261125.log", run("2026-11-25", "15:10", "20261125", normal=True))
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = qsc.main(["--logs", str(path)])
        self.assertEqual(code, 4)  # 日志里没有启动行
        self.assertIn("没有找到", buf.getvalue())

    @staticmethod
    def _factor_first_run(*, normal: bool, before: bool = False) -> list[str]:
        """新版布局，因子检查和信号审计之间可能有候选推送、计划框和其他线程输出。"""
        day, start = ("2026-11-25", "15:10") if before else ("2026-11-26", "03:48")
        t = day + (" 15:12:30" if before else " 03:50:30")
        lines = run(day, start, "20261125", normal=normal)
        block = next(i for i, line in enumerate(lines) if "收盘流水线候选产物统计" in line)
        audit = next(i for i, line in enumerate(lines) if "----- 信号就绪审计：" in line)
        audit_end = next(i for i, line in enumerate(lines) if "----- 信号就绪审计结束" in line)
        factors = [log(t, "----- 明日开盘因子就绪检查：signal_date=20261125 next_trade_date=20261126 -----"),
                   log(t, "  ✅ raw日线: rows=5573 file=20261125.csv"),
                   log(t, "  ✅ A/C计划或空计划文件已生成"),
                   log(t, "----- 明日开盘因子就绪检查结束 -----")]
        broadcast = lines[block + 1:audit]
        if normal:
            broadcast += box(t, "20261125", "20261126")
        if not before:
            factors.insert(2, log(t, "✅ [账户] 账户心跳"))
            broadcast.append(log(t, "启动检查完成"))
        return lines[:block + 1] + factors + broadcast + lines[audit:audit_end + 1] + lines[-2:]

    def _factor_first_check(self, rerun: list[str], first_box: list[str] | None = None) -> qsc.Report:
        old = self._factor_first_run(normal=True, before=True)
        new = switch("2026-11-26", "03:47:41") + rerun
        if first_box is not None:
            new += first_box
        new += box("2026-11-26 04:17:44", "20261125", "20261126")
        return self.check(old, new)

    def test_factor_first_checks_both_sections_without_broadcast_or_heartbeat(self) -> None:
        for normal in (False, True):
            with self.subTest(normal=normal):
                report = self._factor_first_check(self._factor_first_run(normal=normal))
                text = "\n".join(report.lines)
                self.assertEqual(report.code, 0, text)
                self.assertIn("✅ 计划框一致", text)
                self.assertIn("✅ ⑬停手判定 一致", text)

    def test_factor_first_incomplete_sections_or_missing_success_fail(self) -> None:
        for normal in (False, True):
            success = "===== 收盘流水线完成 =====" if normal else "离线数据维护完成："
            for marker in ("----- 明日开盘因子就绪检查：", "----- 明日开盘因子就绪检查结束",
                           "----- 信号就绪审计：", "----- 信号就绪审计结束", success):
                with self.subTest(normal=normal, missing=marker):
                    lines = self._factor_first_run(normal=normal)
                    truncated = [line for line in lines if marker not in line]
                    self.assertEqual(len(truncated), len(lines) - 1)
                    report = self._factor_first_check(truncated)
                    self.assertEqual(report.code, 1, "\n".join(report.lines))

    def test_factor_first_waits_for_thread_end_even_if_success_was_logged(self) -> None:
        lines = self._factor_first_run(normal=False)
        self.assertIn("收盘/采集流水线线程结束", lines[-1])
        report = self._factor_first_check(lines[:-1])
        self.assertEqual(report.code, 3, "\n".join(report.lines))

    def test_factor_first_duplicate_step_index_does_not_count_as_fourteen_steps(self) -> None:
        # 名称及行数全都相同，唯独序号 13 缺失而 14 重复。
        lines = self._factor_first_run(normal=False)
        duplicate = [line.replace("进度：13/14 ", "进度：14/14 ") for line in lines]
        self.assertNotEqual(lines, duplicate)
        report = self._factor_first_check(duplicate)
        self.assertEqual(report.code, 1, "\n".join(report.lines))

    def test_factor_first_changed_factor_or_audit_is_a_difference(self) -> None:
        for original, changed in (("raw日线: rows=5573", "raw日线: rows=5572"),
                                  ("当日 44 -> 44", "当日 44 -> 43")):
            with self.subTest(changed=changed):
                lines = self._factor_first_run(normal=False)
                edited = [line.replace(original, changed) for line in lines]
                self.assertNotEqual(lines, edited)
                report = self._factor_first_check(edited)
                self.assertEqual(report.code, 1, "\n".join(report.lines))
                self.assertIn(changed, "\n".join(report.lines))

    def test_first_box_date_mismatch_cannot_be_hidden_by_later_box(self) -> None:
        for signal, action in (("20261124", "20261126"), ("20261125", "20261127")):
            with self.subTest(signal=signal, action=action):
                wrong = box("2026-11-26 03:52:44", signal, action)
                report = self._factor_first_check(self._factor_first_run(normal=False), first_box=wrong)
                self.assertEqual(report.code, 1, "\n".join(report.lines))


    def _migration(self, replacements=(), *, reference_updates=None, use_reference=True,
                   state_after=None, state_recovers=False):
        held = "A策略 300001.SZ 合成样本 300股（计划20261126平仓）"
        env = "  环境结论：B已删除。"
        before = self._factor_first_run(normal=False, before=True)
        after = self._factor_first_run(normal=False)
        ts = "2026-11-25 15:12:30"
        legacy = "影子净值20261118=95.0000，低于其60日均线100.0000，方案甲停手：A/C/E/D今日都不开新仓"
        reason = "滞后6日净值95.0000低于60日均线100.0000，影子账近三笔已平仓复利-4.50%，两项一致，停手小仓"
        ref = dict(method_id="shadow_nav_lag6_ma60_closed3_v2", shadow_last_date="20261125",
                   action_date="20261126", lag_trading_days=6, ma_window=60, lag_date="20261118",
                   lag_nav=95., lag_ma=100., ma_allowed=False, signals_agree=True, allowed=False,
                   recent_closed_count=3, recent_exit_dates=["20261116", "20261119", "20261123"],
                   recent_compound_return=-.045, reason=reason)
        ref.update(reference_updates or {})
        for lines, text in ((before, legacy), (after, reason)):
            lines[:] = [s.replace("影子净值低于60日均线", text) for s in lines]
            i = next(i for i, s in enumerate(lines) if "信号就绪审计结束" in s)
            if lines is before:
                lines[i:i] = [log(ts, env + "D 盘中策略还会在交易时段单独看实时首板/炸板/情绪。"),
                              log(ts, f"  D策略停止点：已有策略持仓。当前持仓={held}；串行单仓规则优先于其他策略候选判断，不启动新的D盘中监控。")]
            else:
                lines.insert(i, log("2026-11-26 03:50:30", env))
        old_plan = box("2026-11-25 21:00:00", "20261125", "20261126")
        new_plan = box("2026-11-26 04:18:00", "20261125", "20261126")
        old_plan[2:3] = [
            "┃ 当前互斥顺序：①持仓 > ②非D候选/计划(A>C>E) > ③D盘中",
            "┃ 【0】券商仍有本系统策略仓？",
            "┃   ├─ 是 → 不开新仓，确认实际清仓后再等待下一候选 ◄―本次路径",
            "┃   ├─ 是 → 按A>C>E取首个计划执行；D全日不扫描、不记录、不下单",
            "┃   └─ 否", "┃        ↓",
            "┃ 【2】D今日能启动吗？（方案甲停手期、M有持仓或开仓计划时不启动）",
            "┃   ├─ 否 → D全日不扫描、不记录、不下单",
            "┃   └─ 能 → 09:30起盘中扫描/记录，满足正式条件才允许开仓",
            "┃        ├─ D已成交 → 写入持仓并回到【0】", "┃        └─ D未成交/未触发 → 空仓",
        ]
        new_plan[3:3] = ["┃ 【0】券商仍有ACE策略仓？",
                         "┃   ├─ 是 → ACE不开新仓，确认实际清仓后再等待下一候选 ◄―本次路径",
                         "┃   ├─ 是 → 按A>C>E取首个计划执行", "┃   └─ 否 → ACE不开新仓"]
        old_plan.append("┃ ④ D盘中兜底：不启动｜券商仍有本系统策略仓")
        for plan in (old_plan, new_plan):
            plan.append("┃ ★ 不开新仓：券商仍有策略持仓｜" + held)
        pre = switch("2026-11-25", "12:00:00", release="old") + before + old_plan
        post = switch("2026-11-26", "03:47:41", release="new") + after + new_plan
        for a, b in replacements:
            self.assertTrue(any(a in s for s in post))
            post = [s.replace(a, b) for s in post]
        for status in ([state_after] if state_after else []) + (["登录成功"] if state_recovers else []):
            post.append(head("2026-11-26 04:20:00", "[A_SYSTEM] 04:20:00 trade account status: m_strStatus=" + status))
        entries = qsc.read_entries([self.write("migration.log", pre + post)])
        return qsc.check(entries, "new", confirm3_reference=ref if use_reference else None)

    def test_migration_requires_explicit_reference_and_still_checks_trade_status(self):
        self.assertEqual(self._migration(use_reference=False).code, 1)
        self.assertEqual(self._migration(state_after="登录失败").code, 1)
        report = self._migration(state_after="登录失败", state_recovers=True)
        self.assertEqual(report.code, 0, report.lines)
        self.assertIn("期间出现交易登录失败", "\n".join(report.lines))

    def test_migration_rejects_wrong_reference_and_unapproved_differences(self):
        for fields in (dict(action_date="20261127"), dict(recent_compound_return=-.05),
                       dict(lag_nav=96.), dict(allowed=True), dict(method_id="old"),
                       dict(recent_exit_dates=["20261131"] * 3), dict(recent_exit_dates=["20261119"] * 3),
                       dict(recent_exit_dates=["20261032", "20261109", "20261118"])):
            with self.subTest(fields=fields):
                self.assertEqual(self._migration(reference_updates=fields).code, 1)
        for a, b in (("300股", "200股"), ("20261126平仓", "20261127平仓"), ("-4.50%", "-4.51%"),
                     ("停手小仓", "正常仓位"), ("A>C>E", "E>C>A"), ("候选 0 只", "候选 1 只"),
                     ("③ E策略：无候选", "③ E策略：有候选"), ("300001.SZ", "300002.SZ"),
                     ("rows=5573", "rows=5572"), ("当日 44 -> 44", "当日 44 -> 43")):
            with self.subTest(change=a):
                self.assertEqual(self._migration([(a, b)]).code, 1)

    def test_missing_night_baseline_box_is_not_a_pass(self):
        before = run("2026-11-25", "15:10", "20261125", normal=True)
        after = switch("2026-11-26", "03:47:41") + run("2026-11-26", "03:47", "20261125", normal=False)
        after += box("2026-11-26 04:17:44", "20261125", "20261127")
        self.assertEqual(self.check(before, after).code, 4)


if __name__ == "__main__":
    unittest.main()
