"""推送转发程序里的策略 L 晚间信号调度（qmt_native_phase0/qmt_notify_forwarder.py，2026-11-26）。"""
import datetime as dt
import importlib.util
import json
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

PATH = Path(__file__).resolve().parents[1] / "qmt_native_phase0" / "qmt_notify_forwarder.py"
spec = importlib.util.spec_from_file_location("qmt_notify_forwarder_l_test", PATH)
F = importlib.util.module_from_spec(spec)
spec.loader.exec_module(F)
BJ = dt.timezone(dt.timedelta(hours=8))
DAYS = ["20261125", "20261126", "20261127"]


def test_window_evening_today_and_morning_previous_day():
    at = lambda h, m, d=26: dt.datetime(2026, 11, d, h, m, tzinfo=BJ)
    assert F.l_signal_window(at(16, 29), DAYS) == ""
    assert F.l_signal_window(at(16, 30), DAYS) == "20261126"
    assert F.l_signal_window(at(22, 59), DAYS) == "20261126"
    assert F.l_signal_window(at(23, 0), DAYS) == "20261126"                    # 过了 23:00 没生成照样补
    assert F.l_signal_window(at(1, 30, 27), DAYS) == "20261126"                 # 半夜补上一个交易日
    assert F.l_signal_window(at(8, 20, 27), DAYS) == "20261126"
    assert F.l_signal_window(at(9, 10, 27), DAYS) == ""                         # 开盘前 09:10 以后来不及用，不补
    assert F.l_signal_window(at(15, 0, 27), DAYS) == ""                         # 盘中不跑
    assert F.l_signal_window(dt.datetime(2026, 11, 28, 17, 0, tzinfo=BJ), DAYS) == "20261127"   # 周末补最近交易日


class _Proc:
    def __init__(self, code):
        self.returncode = code

    def poll(self):
        return self.returncode


def test_runs_until_done_then_marks_done_and_stops(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setattr(F, "CHECKS_DIR", Path(tmp))
        monkeypatch.setattr(F, "L_SIGNAL", PATH)          # 任意存在的文件即可
        monkeypatch.setattr(F, "l_framework_on", lambda: True)
        monkeypatch.setattr(F, "l_plan_message", lambda sig, morning: ("t", "b"))
        launched = []

        def popen(cmd, **kw):
            launched.append(cmd)
            return _Proc(3 if len(launched) == 1 else 0)

        runner, now = {}, dt.datetime(2026, 11, 26, 17, 0, tzinfo=BJ)
        clock = Mock(wraps=time)
        clock.time.return_value = now.timestamp()
        monkeypatch.setattr(F, "time", clock)
        pushed = []
        push = lambda title, body, alert: pushed.append((title, alert)) or True
        F.maybe_run_l_signal("live", runner, now=now, days=DAYS, popen=popen, push=push)
        assert launched[0][-3:] == ["--signal-date", "20261126", "--write-registry"]
        clock.time.return_value += 599
        F.maybe_run_l_signal("live", runner, now=now, days=DAYS, popen=popen)      # 数据未齐，未满10分钟不重查
        assert len(launched) == 1 and not (Path(tmp) / "l_done_20261126.json").exists()
        clock.time.return_value += 1
        F.maybe_run_l_signal("live", runner, now=now, days=DAYS, popen=popen)      # 满10分钟再试
        F.maybe_run_l_signal("live", runner, now=now, days=DAYS, popen=popen, push=push)  # 返回 0 → 完成标记+推送计划
        assert len(launched) == 2 and (Path(tmp) / "l_done_20261126.json").exists()
        assert pushed == [("t", False)]
        runner["l_started"] = 0
        F.maybe_run_l_signal("live", runner, now=now, days=DAYS, popen=popen)
        assert len(launched) == 2                                                  # 完成后当天不再启动
        F.maybe_run_l_signal("shadow", {}, now=now, days=DAYS, popen=popen)
        assert len(launched) == 2                                                  # 影子模式不跑


class _Hung:
    """一直不结束的 L 程序；kill 之后才算结束。"""

    def __init__(self, dies=True):
        self.returncode, self.killed, self.dies = None, 0, dies

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed += 1
        if self.dies:
            self.returncode = -9

    def wait(self, timeout):
        if self.returncode is None:
            raise F.subprocess.TimeoutExpired("l", timeout)
        return self.returncode


@pytest.fixture
def l_clock(monkeypatch, tmp_path):
    """给定北京时间调用一次 L 调度；时间、启动的进程和推送都可以查。"""
    monkeypatch.setattr(F, "CHECKS_DIR", tmp_path)
    monkeypatch.setattr(F, "L_PLAN_PATH", tmp_path / "plan.json")
    monkeypatch.setattr(F, "L_SIGNAL", PATH)
    monkeypatch.setattr(F, "l_framework_on", lambda: True)
    monkeypatch.setattr(F, "log", lambda text: None)
    clock = Mock(wraps=time)
    monkeypatch.setattr(F, "time", clock)
    procs, pushed, runner = [], [], {}

    def at(hh, mm, ss=0, day=26, *, dies=True, run=F.maybe_run_l_signal):
        now = dt.datetime(2026, 11, day, hh, mm, ss, tzinfo=BJ)
        clock.time.return_value = now.timestamp()
        run("live", runner, now=now, days=DAYS, popen=lambda cmd, **kw: procs.append(_Hung(dies)) or procs[-1],
            push=lambda title, body, alert: pushed.append((title, body)) or True)
        return now

    at.procs, at.pushed, at.runner = procs, pushed, runner
    return at


def test_stuck_l_task_is_stopped_restarted_and_reported_once(l_clock):
    l_clock(17, 0)
    l_clock(17, 39, 59)                                                        # 12-03 跑过 33 分钟才成功：40 分钟内不动它
    assert len(l_clock.procs) == 1 and not l_clock.procs[0].killed and l_clock.pushed == []
    l_clock(17, 40)
    assert l_clock.procs[0].killed == 1 and len(l_clock.procs) == 2            # 结束后马上重来
    (title, body), = l_clock.pushed
    assert title == "⚠️ L计划程序卡住，已自动结束" and "20261126" in body and "40分钟" in body
    l_clock(18, 20)
    assert len(l_clock.procs) == 3 and len(l_clock.pushed) == 1                # 又卡住：再重来，但同一件事只推一次


def test_missing_plan_alert_is_not_blocked_by_a_running_task(l_clock):
    l_clock(22, 55)
    l_clock(23, 0, 30)
    assert l_clock.pushed == []                                                # 正常在跑，等它跑完
    l_clock(23, 5)
    assert [t for t, _ in l_clock.pushed] == ["⚠️ 明日L计划还没生成"]           # 跑了 10 分钟还没完，照常提醒
    l_clock(23, 35)
    assert l_clock.procs[0].killed == 1 and len(l_clock.procs) == 2 and len(l_clock.pushed) == 1    # 夜里只记日志
    l_clock(8, 50, day=27)
    l_clock(9, 9, day=27)
    running = l_clock.procs[-1]
    l_clock(9, 19, day=27)
    assert l_clock.pushed[-1][0] == "⛔ 今日L不开仓：L计划没生成" and running.poll() is None
    count = len(l_clock.procs)
    l_clock(9, 40, day=27)
    assert running.killed == 1 and len(l_clock.procs) == count                 # 09:10 以后只结束，不再启动


def test_task_that_cannot_be_stopped_keeps_its_slot(l_clock):
    l_clock(17, 0, dies=False)
    l_clock(17, 40, run=F.run_l_signal_safely)                                 # 结束不掉：不另开第二个，也不拖垮转发程序
    assert l_clock.procs[0].killed == 1 and len(l_clock.procs) == 1 and l_clock.runner["l_proc"] is l_clock.procs[0]


def test_current_framework_does_not_run_l(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setattr(F, "CHECKS_DIR", Path(tmp))
        monkeypatch.setattr(F, "L_SIGNAL", PATH)
        monkeypatch.setattr(F, "l_framework_on", lambda: False)
        launched = []
        F.maybe_run_l_signal("live", {}, now=dt.datetime(2026, 11, 26, 17, 0, tzinfo=BJ), days=DAYS,
                             popen=lambda cmd, **kw: launched.append(cmd))
        assert launched == []


def test_missing_plan_alerts_once_each(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setattr(F, "CHECKS_DIR", Path(tmp))
        pushed = []
        push = lambda title, body, alert: pushed.append((title, body, alert)) or True
        runner = {}
        F.maybe_alert_l_missing(runner, dt.datetime(2026, 11, 26, 22, 59, tzinfo=BJ), DAYS, push)
        assert pushed == []                                                          # 23:00 前不提醒
        F.maybe_alert_l_missing(runner, dt.datetime(2026, 11, 26, 23, 1, tzinfo=BJ), DAYS, push)
        assert len(pushed) == 1 and "08:20" in pushed[0][1] and "东方财富" in pushed[0][1] and pushed[0][2]
        runner["l_alert_tried"] = 0
        F.maybe_alert_l_missing(runner, dt.datetime(2026, 11, 26, 23, 30, tzinfo=BJ), DAYS, push)
        assert len(pushed) == 1                                                      # 同一信号日只推一次
        runner["l_alert_tried"] = 0
        F.maybe_alert_l_missing(runner, dt.datetime(2026, 11, 27, 9, 15, tzinfo=BJ), DAYS, push)
        assert len(pushed) == 2 and "今日L不开仓" in pushed[1][0] and "甲·临时复核" in pushed[1][1]
        assert "东方财富" in pushed[1][1]
        (Path(tmp) / "l_done_20261127.json").write_text("{}", encoding="utf-8")
        runner["l_alert_tried"] = 0
        F.maybe_alert_l_missing(runner, dt.datetime(2026, 11, 27, 23, 5, tzinfo=BJ), DAYS, push)
        assert len(pushed) == 2                                                      # 当天已完成不提醒


def test_plan_message_ready_and_empty(monkeypatch):
    import json as _json
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "l.json"
        monkeypatch.setattr(F, "L_PLAN_PATH", path)
        path.write_text(_json.dumps({"signals": [
            {"signal_date": "20261126", "planned_buy_date": "20261127", "status": "SIGNAL_READY", "ts_code": "300100.SZ",
             "name": "龙一", "branch": 1, "l_allowed": False, "lhb_source": "eastmoney"},
            {"signal_date": "20261125", "planned_buy_date": "20261126", "status": "NO_CANDIDATE", "ts_code": "",
             "branch": 2}]}, ensure_ascii=False), encoding="utf-8")
        title, body = F.l_plan_message("20261126", morning=False)
        assert title == "📋 明日L计划：龙一" and "300100.SZ" in body and "自身停手" in body and "不递补" in body
        assert "本计划使用东方财富龙虎榜" in body
        title, body = F.l_plan_message("20261125", morning=True)
        assert title == "📋 今日L无计划"
        title, _ = F.l_plan_message("20261120", morning=False)
        assert "读不到" in title


@pytest.fixture
def l_task_paths(tmp_path, monkeypatch):
    checks = tmp_path / "external_checks"
    checks.mkdir()
    signals = tmp_path / "l_signals_recent.json"
    signals.write_text('{"signals": []}', encoding="utf-8")
    audits = tmp_path / "l_reconciliation"
    audits.mkdir()
    monkeypatch.setattr(F, "CHECKS_DIR", checks)
    monkeypatch.setattr(F, "L_PLAN_PATH", signals)
    monkeypatch.setattr(F, "L_SIGNAL", PATH)
    monkeypatch.setattr(F, "l_framework_on", lambda: True)
    return checks, signals, audits


def _write_plan(path, source="eastmoney", *, status="SIGNAL_READY", initial_source=None):
    path.write_text(json.dumps({"signals": [{
        "signal_date": "20261126", "planned_buy_date": "20261127",
        "status": status, "ts_code": "300100.SZ" if status == "SIGNAL_READY" else "",
        "lhb_source": source, "lhb_initial_source": initial_source,
    }]}), encoding="utf-8")


def _write_audit(audits, **result):
    (audits / "20261126.json").write_text(json.dumps({"signal_date": "20261126", **result}), encoding="utf-8")


def test_publishes_plan_before_starting_reconciliation_and_shares_process_slot(l_task_paths, monkeypatch):
    checks, signals, audits = l_task_paths
    monkeypatch.setattr(F, "l_plan_message", lambda sig, morning: ("计划", "正文"))
    now = dt.datetime(2026, 11, 26, 17, 0, tzinfo=BJ)
    runner, launched, pushed = {}, [], []
    original = _Proc(None)

    def popen(cmd, **kwargs):
        launched.append(cmd[-4:])
        return original if len(launched) == 1 else _Proc(3)

    def push(title, body, alert):
        pushed.append((title, alert))
        return True

    _write_plan(signals)
    F.maybe_run_l_signal("live", runner, now=now, days=DAYS, popen=popen, push=push)
    F.maybe_run_l_signal("live", runner, now=now, days=DAYS, popen=popen, push=push)
    assert launched == [[str(PATH), "--signal-date", "20261126", "--write-registry"]]
    assert not (checks / "l_done_20261126.json").is_file()
    assert pushed == []

    original.returncode = 0
    F.maybe_run_l_signal("live", runner, now=now, days=DAYS, popen=popen, push=push)
    assert launched[-1] == ["--signal-date", "20261126", "--reconcile-only", "--write-registry"]
    assert (checks / "l_done_20261126.json").is_file()
    assert pushed == [("计划", False)]

    _write_audit(audits, status="MATCHED", changed_candidates=False)
    F.maybe_run_l_signal("live", runner, now=now, days=DAYS, popen=popen, push=push)
    F.maybe_run_l_signal("live", {}, now=now, days=DAYS, popen=popen, push=push)
    assert len(launched) == 2
    assert pushed == [("计划", False)]


def test_pending_reconciliation_survives_restart_and_waits_ten_minutes(l_task_paths, monkeypatch):
    clock = Mock(wraps=time)
    clock.time.return_value = int(time.time())
    monkeypatch.setattr(F, "time", clock)
    checks, signals, audits = l_task_paths
    now = dt.datetime(2026, 11, 27, 9, 10, tzinfo=BJ)
    _write_plan(signals, status="NO_CANDIDATE")
    (checks / "l_done_20261126.json").touch()
    launched, pushed = [], []

    def popen(cmd, **kwargs):
        launched.append(cmd[-3:])
        if len(launched) == 3:
            _write_audit(audits, status="MATCHED", changed_candidates=False)
            return _Proc(0)
        return _Proc(3)

    def push(title, body, alert):
        pushed.append(title)
        return True

    def call(runner):
        F.maybe_run_l_signal("live", runner, now=now, days=DAYS, popen=popen, push=push)

    runner = {}
    call(runner)
    call(runner)
    call({})
    assert launched == [["--signal-date", "20261126", "--reconcile-only"]]
    for attempt in (2, 3):
        then = clock.time.return_value
        os.utime(checks / "l_reconciliation_20261126.log", (then, then))
        clock.time.return_value += 599
        call({})
        assert len(launched) == attempt - 1
        clock.time.return_value += 1
        runner = {}
        call(runner)
        assert len(launched) == attempt
        call(runner)
    call({})
    assert len(launched) == 3 and pushed == []


def test_cl_attachment_keeps_its_own_twenty_minute_interval(l_task_paths, monkeypatch):
    _, signals, _ = l_task_paths
    ref = {"signal_date": DAYS[1], "planned_buy_date": DAYS[2]}
    (signals.parent / "cl_reference.json").write_text(json.dumps(ref), encoding="utf-8")
    plan = dict(ref, status="SIGNAL_READY", l_allowed=True, ts_code="300001.SZ")
    clock = Mock(wraps=time)
    clock.time.return_value = 10000
    monkeypatch.setattr(F, "time", clock)
    runner = {}
    assert F.needs_cl_attachment(plan, runner)
    clock.time.return_value += 1199
    assert not F.needs_cl_attachment(plan, runner)
    clock.time.return_value += 1
    assert F.needs_cl_attachment(plan, runner)


def test_due_new_signal_runs_before_older_reconciliation(l_task_paths):
    checks, signals, _ = l_task_paths
    _write_plan(signals)
    (checks / "l_done_20261126.json").touch()
    launched = []
    F.maybe_run_l_signal("live", {}, now=dt.datetime(2026, 11, 27, 16, 30, tzinfo=BJ),
                         days=DAYS + ["20261130"], popen=lambda cmd, **kw: launched.append(cmd[-3:]) or _Proc(3))
    assert launched == [["--signal-date", "20261127", "--write-registry"]]


def test_amount_only_difference_is_archived_without_another_push(l_task_paths):
    checks, signals, audits = l_task_paths
    _write_plan(signals)
    (checks / "l_done_20261126.json").touch()
    _write_audit(audits, status="MISMATCH", changed_candidates=False, public_first="300100.SZ",
                 tushare_first="300100.SZ", plan_replaced=False)
    now = dt.datetime(2026, 11, 26, 17, 0, tzinfo=BJ)
    for _ in range(2):
        F.maybe_run_l_signal("live", {}, now=now, days=DAYS,
                             popen=lambda *a, **kw: pytest.fail("已完成审计不重复运行"),
                             push=lambda *a: pytest.fail("候选一致不重复推送"))


def test_changed_candidates_send_one_corrected_plan_after_restart(l_task_paths, monkeypatch):
    checks, signals, audits = l_task_paths
    _write_plan(signals, "tushare")
    (checks / "l_done_20261126.json").touch()
    _write_audit(audits, status="MISMATCH", changed_candidates=True, plan_replaced=True,
                 public_first="300100.SZ", tushare_first="300200.SZ", tushare_count=9,
                 tushare_candidates=[{"ts_code": "300200.SZ", "name": "龙一"}, "300300.SZ", "300400.SZ", "300500.SZ"])
    monkeypatch.setattr(F, "l_plan_message", lambda sig, morning: ("今日L计划", "以300200.SZ为首选"))
    now = dt.datetime(2026, 11, 27, 8, 30, tzinfo=BJ)
    pushed = []

    def push(title, body, alert):
        pushed.append((title, body, alert))
        return len(pushed) == 2

    def call(runner):
        F.maybe_run_l_signal("live", runner, now=now, days=DAYS,
                             popen=lambda *a, **kw: pytest.fail("已更正计划不重跑"), push=push)

    runner = {}
    call(runner)
    call(runner)
    marker = checks / "l_reconciliation_notice_20261126.json"
    assert len(pushed) == 1 and not marker.is_file()
    runner["l_reconciliation_alert_tried"]["20261126"] -= F.L_PUSH_RETRY_SECONDS + 1
    call(runner)
    call({})
    assert len(pushed) == 2 and marker.is_file()
    assert pushed[-1][0] == "📋 L计划更新｜以Tushare为准"
    assert "已更新正式计划" in pushed[-1][1] and "以300200.SZ为首选" in pushed[-1][1]
    assert "共9只候选，前3名为龙一(300200.SZ)、300300.SZ、300400.SZ" in pushed[-1][1]
    assert "300500.SZ" not in pushed[-1][1]


def test_changed_candidates_after_cutoff_report_tushare_list_without_replacing_plan(l_task_paths, monkeypatch):
    checks, signals, audits = l_task_paths
    _write_plan(signals)
    (checks / "l_done_20261126.json").touch()
    _write_audit(audits, status="MISMATCH", changed_candidates=True, plan_replaced=False,
                 public_first="300100.SZ", tushare_first="300200.SZ", tushare_count=2,
                 tushare_candidates=[{"ts_code": "300200.SZ", "name": "龙一"}, {"ts_code": "300300.SZ"}])
    monkeypatch.setattr(F, "l_plan_message", lambda *a, **kw: pytest.fail("已过截止不读取新计划"))
    pushed = []
    F.maybe_run_l_signal("live", {}, now=dt.datetime(2026, 11, 27, 10, 30, tzinfo=BJ),
                        days=DAYS, popen=lambda *a, **kw: pytest.fail("已完成对账不重跑"),
                        push=lambda title, body, alert: pushed.append(body) or True)
    assert len(pushed) == 1 and "已过11-27开仓计划更新截止时间" in pushed[0]
    assert "共2只候选，前2名为龙一(300200.SZ)、300300.SZ" in pushed[0]


def test_restart_can_resume_an_interrupted_tushare_replacement(l_task_paths):
    checks, signals, audits = l_task_paths
    _write_plan(signals, "tushare", initial_source="eastmoney")
    (checks / "l_done_20261126.json").touch()
    _write_audit(audits, status="APPLYING", changed_candidates=True, plan_replaced=False,
                 public_first="300100.SZ", tushare_first="300200.SZ")
    launched = []
    F.maybe_run_l_signal("live", {}, now=dt.datetime(2026, 11, 27, 8, 30, tzinfo=BJ),
                        days=DAYS, popen=lambda cmd, **kw: launched.append(cmd[-4:]) or _Proc(3),
                        push=lambda *a: pytest.fail("恢复完成之前不通知"))
    assert launched == [["--signal-date", "20261126", "--reconcile-only", "--write-registry"]]


@pytest.mark.parametrize("source,published", [(None, True), ("eastmoney", False), ("tushare", True)])
def test_reconciliation_requires_published_fallback_plan(source, published, l_task_paths):
    checks, signals, _ = l_task_paths
    _write_plan(signals, source)
    if published:
        (checks / "l_done_20261126.json").touch()
    F.maybe_run_l_signal("live", {}, now=dt.datetime(2026, 11, 27, 10, 0, tzinfo=BJ),
                        days=DAYS, popen=lambda *a, **kw: pytest.fail("此计划无需对账"),
                        push=lambda *a: True)


def test_scheduling_failure_never_stops_other_duties_and_still_alerts(monkeypatch):
    """L 调度出错（2026-12-10起）：不抛出、同一个错误只记一次日志；到点没生成计划的提醒照样推，且只推一次。"""
    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setattr(F, "CHECKS_DIR", Path(tmp))
        monkeypatch.setattr(F, "L_SIGNAL", PATH)
        monkeypatch.setattr(F, "l_framework_on", lambda: True)
        logged, pushed = [], []
        monkeypatch.setattr(F, "log", logged.append)
        push = lambda title, body, alert: pushed.append((title, alert)) or True

        class _Broken:
            def poll(self):
                raise OSError("进程句柄坏了")

        runner, late = {"l_proc": _Broken()}, dt.datetime(2026, 11, 26, 23, 5, tzinfo=BJ)
        for _ in range(3):                                                # 不抛出，主循环照常往下走
            F.run_l_signal_safely("live", runner, now=late, days=DAYS, popen=None, push=push)
        failures = [line for line in logged if "scheduling failed" in line]
        assert len(failures) == 1 and "进程句柄坏了" in failures[0]
        assert pushed == [("⚠️ 明日L计划还没生成", True)]                  # 出错前没走到的提醒单独补上，只推一次

        runner["l_proc"] = None                                           # 恢复正常：清掉错误记录，照常启动
        launched = []
        popen = lambda cmd, **kw: launched.append(cmd) or _Proc(None)
        F.run_l_signal_safely("live", runner, now=late, days=DAYS, popen=popen, push=push)
        assert "l_error" not in runner and launched[0][-3:] == ["--signal-date", "20261126", "--write-registry"]

        def boom(cmd, **kw):
            raise OSError("磁盘满")

        runner = {}
        F.run_l_signal_safely("live", runner, now=dt.datetime(2026, 11, 26, 17, 0, tzinfo=BJ), days=DAYS,
                              popen=boom, push=push)
        assert runner["l_error"] == "OSError: 磁盘满" and len(pushed) == 1   # 还没到 23:00，不提醒


def test_external_checks_failure_never_stops_other_duties_and_alerts_once_late(monkeypatch):
    """启动 QMT 外策略检查出错（2026-12-10起）：不抛出、同一个错误只记一次；22:30 以后当天没完成才补推日报没生成，只推一次。"""
    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setattr(F, "CHECKS_DIR", Path(tmp))
        logged, pushed = [], []
        monkeypatch.setattr(F, "log", logged.append)
        push = lambda title, body, alert: pushed.append((title, body, alert)) or True

        def broken(mode, runner):
            raise OSError("磁盘满")

        monkeypatch.setattr(F, "maybe_run_checks", broken)
        runner = {}
        at = lambda h, m: dt.datetime(2026, 11, 26, h, m, tzinfo=BJ)
        for _ in range(3):
            F.run_checks_safely("live", runner, now=at(19, 0), days=DAYS, push=push)
        failures = [line for line in logged if "scheduling failed" in line]
        assert len(failures) == 1 and "磁盘满" in failures[0] and not pushed       # 还没到 22:30，不提醒
        for _ in range(3):
            F.run_checks_safely("live", runner, now=at(22, 31), days=DAYS, push=push)
        assert len(pushed) == 1 and pushed[0][0] == "⚠️ 今天的方案甲策略日报没有生成" and pushed[0][2]
        assert "OSError: 磁盘满" in pushed[0][1] and (Path(tmp) / "failed_20261126.json").is_file()
        runner.pop("checks_alert_tried")
        F.run_checks_safely("live", runner, now=at(22, 50), days=DAYS, push=push)
        assert len(pushed) == 1                                                  # 有标记，一天只推一次

        runner, pushed[:] = {}, []
        (Path(tmp) / "failed_20261126.json").unlink()
        (Path(tmp) / "done_20261126.json").write_text("{}", encoding="utf-8")
        F.run_checks_safely("live", runner, now=at(22, 40), days=DAYS, push=push)
        assert not pushed                                                        # 当天检查已完成，不提醒
        F.run_checks_safely("shadow", {}, now=dt.datetime(2026, 11, 27, 22, 40, tzinfo=BJ), days=DAYS, push=push)
        assert not pushed                                                        # 影子模式不提醒

        monkeypatch.setattr(F, "maybe_run_checks", lambda mode, runner: None)
        runner = {"checks_error": "OSError: 磁盘满"}
        F.run_checks_safely("live", runner, now=at(22, 40), days=DAYS, push=push)
        assert "checks_error" not in runner                                      # 恢复正常后清掉


def test_external_checks_missing_input_reports_late_without_scheduler_exception(tmp_path, monkeypatch):
    monkeypatch.setattr(F, "CHECKS_DIR", tmp_path / "checks")
    monkeypatch.setattr(F, "CHECKS", PATH)
    monkeypatch.setattr(F, "EXPORT_DIR", tmp_path)
    pushed = []
    push = lambda title, body, alert: pushed.append((title, body, alert)) or True
    runner = {}
    F.run_checks_safely("live", runner, now=dt.datetime(2026, 11, 26, 22, 29, tzinfo=BJ), days=DAYS, push=push)
    assert not pushed
    F.run_checks_safely("live", runner, now=dt.datetime(2026, 11, 26, 22, 30, tzinfo=BJ), days=DAYS, push=push)
    assert "checks_error" not in runner
    assert len(pushed) == 1 and "未收到QMT成交汇总导出" in pushed[0][1]
    assert (F.CHECKS_DIR / "failed_20261126.json").is_file()


def test_external_checks_do_not_warn_after_the_daily_report_was_delivered(tmp_path, monkeypatch):
    monkeypatch.setattr(F, "CHECKS_DIR", tmp_path)
    (tmp_path / "daily_20261126.json").write_text("{}", encoding="utf-8")
    pushed = []
    F.alert_checks_not_run("live", {}, now=dt.datetime(2026, 11, 26, 22, 30, tzinfo=BJ), days=DAYS,
                           push=lambda *args: pushed.append(args) or True)
    assert not pushed


def test_main_loop_uses_the_guarded_schedulers():
    source = PATH.read_text(encoding="utf-8")
    assert "run_checks_safely(args.mode, runner)" in source
    assert "            maybe_run_checks(args.mode, runner)" not in source
    assert "run_l_signal_safely(args.mode, runner)" in source
    assert "run_close_reference_safely(args.mode, runner)" in source
    assert "            maybe_run_l_signal(args.mode, runner)" not in source


def test_forwarder_late_cl_uses_same_process_slot_and_never_replaces_after_0910(tmp_path, monkeypatch):
    sig, buy = DAYS[-2:]
    monkeypatch.setattr(F, "CHECKS_DIR", tmp_path)
    monkeypatch.setattr(F, "L_SIGNAL", PATH)
    monkeypatch.setattr(F, "l_framework_on", lambda: True)
    monkeypatch.setattr(F, "L_PLAN_PATH", tmp_path / "l_signals_recent.json")
    (tmp_path / ("l_done_%s.json" % sig)).touch()
    ref = {"signal_date": sig, "planned_buy_date": buy, "preference": "C"}
    plan = dict(signal_date=sig, planned_buy_date=buy, status="SIGNAL_READY", l_allowed=True,
                ts_code="300001.SZ", lhb_source="tushare")
    F.L_PLAN_PATH.write_text(json.dumps([plan]))
    launched, runner = [], {}
    def run(t):
        F.maybe_run_l_signal("live", runner, now=t, days=DAYS, push=lambda *args: pytest.fail("重复推送"),
                             popen=lambda cmd, **kw: launched.append(cmd) or _Proc(0))
    evening = dt.datetime(2026, 11, 26, 19, tzinfo=BJ)
    run(evening)
    assert not launched
    (tmp_path / "cl_reference.json").write_text(json.dumps(ref))
    run(evening)
    assert "--attach-cl-only" in launched[0] and "--write-registry" in launched[0]
    run(evening)
    assert len(launched) == 1
    runner.clear()
    run(dt.datetime(2026, 11, 27, 9, 10, tzinfo=BJ))
    assert len(launched) == 1


def test_l_notification_delegation_requires_confirmed_matching_pair(monkeypatch):
    sig, buy = "20261126", "20261127"
    review = dict(signal=sig, action=buy, wait_data=True)
    data = dict(initial_plan=buy, close_review=review, initial_l_codes=["300100.SZ"])
    def read(_, paths):
        return "", {paths[0]: json.dumps(data).encode()}
    monkeypatch.setattr(F.qn_state_sink, "read_committed_snapshot", read)
    assert F._paired_close_notice(sig, buy, "300100.SZ")
    assert not F._paired_close_notice("20261125", buy, "300100.SZ")
    assert not F._paired_close_notice(sig, "20261130", "300100.SZ")
    assert not F._paired_close_notice(sig, buy, "300200.SZ")
    data.clear()
    assert not F._paired_close_notice(sig, buy, "300100.SZ")
    monkeypatch.setattr(F.qn_state_sink, "read_committed_snapshot", Mock(side_effect=ValueError))
    assert not F._paired_close_notice(sig, buy, "300100.SZ")


@pytest.mark.parametrize("held,already_seen,expected", [(True, False, 0), (False, True, 0), (False, False, 1)])
def test_l_held_skips_followup_but_late_entry_gets_initial(l_task_paths, monkeypatch, held, already_seen, expected):
    checks, signals, _ = l_task_paths
    _write_plan(signals)
    monkeypatch.setattr(F, "l_plan_message", lambda *a, **kw: ("📋 明日L计划：示例", "正文"))
    sig, buy = "20261126", "20261127"
    data = dict(initial_plan=buy, initial_l_held=held, initial_l_codes=["300100.SZ"] if already_seen else [],
                close_review=dict(signal=sig, action=buy, wait_data=not held))
    monkeypatch.setattr(F.qn_state_sink, "read_committed_snapshot",
                        lambda _, paths: ("", {paths[0]: json.dumps(data).encode()}))
    runner = {"l_proc": _Proc(0), "l_proc_date": sig}
    push = Mock(return_value=True)
    now = dt.datetime(2026, 11, 26, 17, 15, tzinfo=BJ)
    F.maybe_run_l_signal("live", runner, now, DAYS, popen=Mock(return_value=_Proc(None)), push=push)
    assert push.call_count == expected
    if expected:
        assert push.call_args.args[:2] == ("📋 明日L计划：示例（初选待审核）", "正文")
