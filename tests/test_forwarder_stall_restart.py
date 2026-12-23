"""推送转发程序：开仓、收盘时段停摆 3 分钟就报警；Windows 更新等重启时提醒（2026-12-23，用户同意）。"""
import datetime as dt
import importlib.util
import sys
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

PATH = Path(__file__).resolve().parents[1] / "qmt_native_phase0" / "qmt_notify_forwarder.py"
spec = importlib.util.spec_from_file_location("qmt_notify_forwarder_stall_test", PATH)
F = importlib.util.module_from_spec(spec)
spec.loader.exec_module(F)
BJ = dt.timezone(dt.timedelta(hours=8))
DAYS = ["20261224", "20261225", "20261228"]


def at(hh, mm, ss=0, day=24):
    return dt.datetime(2026, 12, day, hh, mm, ss, tzinfo=BJ).timestamp()


def test_three_minutes_only_while_opening_or_closing_on_a_trading_day(monkeypatch):
    limit = lambda now, normal=600: F.stall_limit(now, normal, DAYS)
    assert [limit(at(*t)) for t in ((9, 9, 59), (9, 10), (9, 35, 59), (9, 36), (14, 49, 59), (14, 50), (15, 0, 59), (15, 1))] == [
        600, 180, 180, 600, 600, 180, 180, 600]
    assert limit(at(9, 20, day=26)) == 600                                     # 周六
    assert limit(at(9, 20), 60) == 60                                          # 只会收紧，不会放宽
    monkeypatch.setattr(F, "open_dates", MagicMock(side_effect=ValueError))    # 日历读不了照旧
    assert F.stall_limit(at(9, 20), 600) == 600


@pytest.fixture
def sent(monkeypatch):
    out = []
    monkeypatch.setattr(F, "send", lambda base, path: out.append(urllib.parse.unquote(path)) or True)
    monkeypatch.setattr(F, "log", lambda text: None)
    return out


def test_alarm_in_the_opening_window_and_no_false_recovery_when_it_ends(sent):
    state = {"alive_at": at(9, 32, 30)}
    check = lambda now: F.check_stall(state, "http://b", now, F.stall_limit(now, 600, DAYS))
    check(at(9, 35, 20))
    assert sent == []                                                          # 170 秒
    check(at(9, 35, 40))
    assert len(sent) == 1 and "🛑 A_System策略已停止输出" in sent[0] and "已3分钟没有任何输出" in sent[0]
    check(at(9, 36, 10))                                                       # 时限放回 10 分钟，但还是没有新输出
    check(at(9, 50))
    assert len(sent) == 1
    state["alive_at"] = at(9, 51)
    check(at(9, 51, 3))
    assert len(sent) == 2 and "✅ A_System策略已恢复输出" in sent[1] and "stall_alarm_at" not in state


def test_restart_notice_first_then_every_friday_until_done(sent):
    state, pushed, waiting = {}, [], [at(16, 2, day=5)]
    check = lambda *when, **kw: F.watch_restart(state, at(*when, **kw), probe=lambda: waiting[0],
                                                push=lambda title, body, alert: pushed.append((title, body, alert)) or True)
    check(23, 0, day=23)                                                       # 夜里不推
    assert pushed == []
    check(7, 59)
    check(8, 59)
    assert len(pushed) == 1 and "12-05 16:02起" in pushed[0][1] and "周六" in pushed[0][1] and pushed[0][2] is False
    for hour in range(10, 22):
        check(hour, 0)
    check(15, 0, day=25)
    assert len(pushed) == 1
    check(16, 0, day=25)                                                       # 周五 15:30 后再提醒一次，当天只一次
    check(17, 0, day=25)
    check(16, 0, day=28)
    assert len(pushed) == 2
    waiting[0] = None                                                          # 重启完：清掉，下次有新的更新再从头提醒
    check(17, 0, day=28)
    assert "restart_pushed" not in state
    waiting[0] = 0.0
    check(18, 0, day=28)
    assert len(pushed) == 3 and "起已装好" not in pushed[2][1]


def test_restart_notice_checks_hourly_and_retries_a_failed_push(sent):
    state, probe, push = {}, MagicMock(return_value=0.0), MagicMock(side_effect=[False, True])
    for minute in (0, 1, 59):
        F.watch_restart(state, at(10, minute), probe=probe, push=push)
    assert probe.call_count == push.call_count == 1
    F.watch_restart(state, at(11, 0), probe=probe, push=push)
    F.watch_restart(state, at(12, 0), probe=probe, push=push)
    assert push.call_count == 2 and state["restart_pushed"] == "20261224"


def test_pending_restart_reads_the_two_registry_keys(monkeypatch):
    keys, value = {F.RESTART_KEY, F.RESTART_SINCE_KEY}, [int(at(16, 2, day=5) * 1000)]

    def open_key(root, name, reserved, access):
        if name not in keys:
            raise FileNotFoundError(name)
        return MagicMock()

    fake = SimpleNamespace(HKEY_LOCAL_MACHINE=1, KEY_READ=2, KEY_WOW64_64KEY=4, OpenKey=open_key,
                           QueryValueEx=lambda key, name: (value[0], 11))
    monkeypatch.setitem(sys.modules, "winreg", fake)
    monkeypatch.setattr(F, "time", SimpleNamespace(time=lambda: at(10, 0)))
    assert F.pending_restart() == at(16, 2, day=5)
    for bad in ("", None, 5, 10 ** 17):                                        # 时间读不懂：照样提醒，只是不写日期
        value[0] = bad
        assert F.pending_restart() == 0.0
    keys.discard(F.RESTART_SINCE_KEY)
    assert F.pending_restart() == 0.0
    keys.clear()
    assert F.pending_restart() is None                                         # 没有在等重启
    monkeypatch.setitem(sys.modules, "winreg", None)
    assert F.pending_restart() is None                                         # 不是 Windows


def test_main_loop_uses_the_tight_limit_and_checks_for_a_restart(monkeypatch, tmp_path):
    seen = {}
    for name in ("scan", "watch_sync", "watch_qmt_process", "refresh_calendar", "watch_client_stops", "log"):
        monkeypatch.setattr(F, name, MagicMock())
    monkeypatch.setattr(F, "STATE", tmp_path / "state.json")
    monkeypatch.setattr(F, "ROOT", tmp_path)
    monkeypatch.setattr(F, "bark_base", lambda: "http://b")
    monkeypatch.setattr(F, "qmt_running", lambda: None)
    monkeypatch.setattr(F, "make_state_sink", lambda mode: None)
    monkeypatch.setattr(F, "stall_limit", lambda now, normal: seen.setdefault("normal", normal) and 180)
    monkeypatch.setattr(F, "check_stall", lambda state, base, now, seconds, stopped: seen.update(seconds=seconds))
    monkeypatch.setattr(F, "watch_restart", MagicMock(side_effect=OSError("注册表读不了")))    # 出错不拖垮转发程序
    monkeypatch.setattr(sys, "argv", ["forwarder", "--once"])
    F.main()
    assert seen == {"normal": 600.0, "seconds": 180} and F.watch_restart.call_count == 1 and F.STATE.is_file()
