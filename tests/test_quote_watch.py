"""盘中行情落后检查（2026-12-10，src/daemon/quote_watch.py）：落后连续两次超过2分钟推一次，恢复连续两次推一次。"""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from src.daemon import quote_watch as QW

BJ = dt.timezone(dt.timedelta(hours=8))


def at(hhmm: str, day: str = "20261211") -> dt.datetime:
    return dt.datetime.strptime(day + hhmm, "%Y%m%d%H%M").replace(tzinfo=BJ)


def quotes(clock: str | None, day: str = "20261211", stale_other: str = "13:00:00") -> dict:
    """第一只参考股票的行情时间是clock，其余几只更旧（检查看最新的那一只）。"""
    out = {code: SimpleNamespace(raw={"timetag": "%s %s" % (day, stale_other)}) for code in QW.QUOTE_WATCH_CODES}
    if clock is not None:
        out[QW.QUOTE_WATCH_CODES[0]] = SimpleNamespace(raw={"timetag": "%s %s" % (day, clock)})
    return out


@pytest.fixture
def pushes(monkeypatch):
    sent = []
    monkeypatch.setattr(QW, "_notify", lambda _e, title, body, **_k: sent.append((title, body)) or True)
    monkeypatch.setattr(QW, "is_trade_day", lambda _d: True)
    monkeypatch.setattr(QW, "_state", {"day": "", "bad": 0, "good": 0, "alerted": False, "worst": 0.0})
    return sent


def test_freshest_quote_decides_and_missing_times_are_ignored():
    now = at("1430")
    assert QW.freshest_quote_age(quotes("14:29:58"), now) == pytest.approx(2.0)
    assert QW.freshest_quote_age({}, now) is None
    assert QW.freshest_quote_age({QW.QUOTE_WATCH_CODES[0]: SimpleNamespace(raw={})}, now) is None


def test_alerts_once_after_two_lagging_checks_then_reports_recovery(pushes):
    assert QW.quote_watch_tick(at("1425"), quotes("14:24:50")) == "ok"
    assert QW.quote_watch_tick(at("1426"), quotes("14:23:00")) == "lagging"      # 第一次落后不推，防偶发
    assert QW.quote_watch_tick(at("1427"), quotes("14:23:10")) == "alerted"
    assert QW.quote_watch_tick(at("1428"), quotes("14:23:20")) == "lagging"      # 同一次落后不重复推
    assert len(pushes) == 1 and "QMT行情落后4分钟" in pushes[0][0] and "收盘集合竞价" in pushes[0][1]
    assert QW.quote_watch_tick(at("1440"), quotes("14:39:55")) == "ok"           # 恢复要连续两次
    assert QW.quote_watch_tick(at("1441"), quotes("14:40:58")) == "recovered"
    assert len(pushes) == 2 and "已恢复" in pushes[1][0] and "最多约5分钟" in pushes[1][1]


def test_outside_trading_windows_and_unknown_times_do_nothing(pushes):
    for hhmm in ("0925", "1130", "1200", "1457", "1510"):
        assert QW.quote_watch_tick(at(hhmm), quotes("08:00:00")) == "idle"
    assert QW.quote_watch_tick(at("1000"), {}) == "unknown"
    assert not pushes


def test_new_day_resets_state(pushes):
    QW.quote_watch_tick(at("1426", "20261210"), quotes("14:20:00", "20261210"))
    QW.quote_watch_tick(at("1427", "20261210"), quotes("14:20:00", "20261210"))
    assert len(pushes) == 1
    assert QW.quote_watch_tick(at("0931"), quotes("09:30:59")) == "ok"
    assert QW._state["alerted"] is False and QW._state["day"] == "20261211"


def test_still_sixty_seconds_old_does_not_send_recovery(pushes):
    QW.quote_watch_tick(at("1426"), quotes("14:23:00"))
    assert QW.quote_watch_tick(at("1427"), quotes("14:23:00")) == "alerted"
    for now, clock in (("1430", "14:29:00"), ("1431", "14:30:00")):
        assert QW.quote_watch_tick(at(now), quotes(clock)) == "lagging"
    assert len(pushes) == 1


def test_missing_old_and_future_times_trigger_unknown_alert(pushes):
    assert QW.quote_watch_tick(at("1426"), quotes("14:25:00", day="20261210")) == "unknown"
    assert QW.quote_watch_tick(at("1427"), quotes("14:28:00", stale_other="14:29:00")) == "alerted"
    assert "无法核验" in pushes[0][0]


def test_retries_alert_and_recovery_when_push_fails(monkeypatch, pushes):
    results = iter((False, True, False, True))

    def push(_event, title, body, **kwargs):
        pushes.append((title, body))
        return next(results)

    monkeypatch.setattr(QW, "_notify", push)
    assert QW.quote_watch_tick(at("1426"), {}) == "unknown"
    assert QW.quote_watch_tick(at("1427"), {}) == "unknown"
    assert QW.quote_watch_tick(at("1428"), {}) == "alerted"
    assert QW.quote_watch_tick(at("1430"), quotes("14:29:50")) == "ok"
    assert QW.quote_watch_tick(at("1431"), quotes("14:30:50")) == "ok"
    assert QW.quote_watch_tick(at("1432"), quotes("14:31:50")) == "recovered"
    assert len(pushes) == 4
