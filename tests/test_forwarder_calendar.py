"""转发程序把交易日历文件延长到明年；快到期还没延长就提醒。全部用临时文件。"""
import datetime as dt
from pathlib import Path
from unittest.mock import Mock

import pytest

from qmt_native_phase0 import qmt_notify_forwarder as fwd
from qmt_native_phase0 import qn_candidate_review as review

HEAD = "exchange,cal_date,is_open,pretrade_date"
OLD = ["SSE,20261231,1,20261230", "SSE,20261230,1,20261229", "SSE,20261229,1,20261228", "SSE,20190101,0,20181228"]
NEXT = [("20261230", True), ("20261231", True), ("20270101", False), ("20270102", False), ("20270103", False),
        ("20270104", True), ("20270105", True)]


@pytest.fixture
def path(tmp_path):
    file = tmp_path / "trade_calendar.csv"
    file.write_text("\n".join([HEAD] + OLD) + "\n", encoding="utf-8-sig")
    return file


def opened(path):
    rows = [line.split(",") for line in path.read_text(encoding="utf-8-sig").splitlines()[1:]]
    return sorted(r[1] for r in rows if r[2] == "1")


def test_extends_future_keeps_history_and_unlocks_new_year(path):
    before = review.window(dt.datetime(2026, 12, 31, 18, tzinfo=review.BJ), opened(path))
    assert before is None                       # 原来跨年后公告核验不启动，四个策略都不开仓
    assert fwd.extend_calendar_file(NEXT, "20261230", path) == 5
    lines = path.read_text(encoding="utf-8-sig").splitlines()
    assert lines[0] == HEAD and lines[-4:] == OLD
    assert "SSE,20270104,1,20261231" in lines and "SSE,20270105,1,20270104" in lines
    assert review.window(dt.datetime(2026, 12, 31, 18, tzinfo=review.BJ), opened(path)) == ("20261231", "20270104", "CLOSE")
    assert review.window(dt.datetime(2027, 1, 4, 8, 40, tzinfo=review.BJ), opened(path))[2] == "PREOPEN"
    stamp = path.stat().st_mtime_ns
    assert fwd.extend_calendar_file(NEXT, "20261230", path) == 0 and path.stat().st_mtime_ns == stamp


def test_holiday_correction_applies_to_future_only(path):
    fwd.extend_calendar_file(NEXT, "20261230", path)
    changed = [(d, False if d == "20270104" else o) for d, o in NEXT] + [("20261229", False)]
    assert fwd.extend_calendar_file(changed, "20261230", path) == 2   # 01-04 改休市，01-05 的前一交易日跟着变
    assert "20270104" not in opened(path) and "20261229" in opened(path)


@pytest.mark.parametrize("text,today", [("a,b\n1,2\n", "20261230"), ("\n".join([HEAD] + OLD), "20270201")])
def test_unexpected_file_is_never_rewritten(path, text, today):
    path.write_text(text, encoding="utf-8-sig")
    before = path.read_bytes()
    with pytest.raises(ValueError):
        fwd.extend_calendar_file(NEXT, today, path)
    assert path.read_bytes() == before


def test_alert_once_a_day_when_running_out(path):
    state, push = {}, Mock(return_value=False)
    fwd.alert_calendar_end(state, "20261230", push, path)
    push.return_value = True
    fwd.alert_calendar_end(state, "20261230", push, path)
    fwd.alert_calendar_end(state, "20261230", push, path)
    assert push.call_count == 2 and "交易日历快到期" in push.call_args.args[0]


def test_refresh_calls_extend_only_when_given(monkeypatch):
    monkeypatch.setattr(fwd, "env_value", lambda key: "token")
    now = dt.datetime(2026, 12, 30, 9, tzinfo=fwd.BJ).timestamp()
    lines = (Path(__file__).resolve().parents[1] / "data/raw/trade_calendar.csv").read_text(encoding="utf-8-sig").splitlines()[1:]
    rows = sorted((r.split(",")[1], r.split(",")[2] == "1") for r in lines if r.split(",")[1] >= "20261001")
    fetch, write, extend, alert = Mock(return_value=rows), Mock(), Mock(side_effect=OSError("busy")), Mock()
    assert fwd.refresh_calendar({}, now, fetch=fetch, write=write)
    state = {}
    assert fwd.refresh_calendar(state, now, fetch=fetch, write=write, extend=extend, alert=alert)
    extend.assert_called_once_with(rows, "20261230")
    alert.assert_called_once_with(state, "20261230")
    assert state["calendar_next"] == now + fwd.CAL_RETRY_SECONDS      # 文件没延长成功，一小时后再试
