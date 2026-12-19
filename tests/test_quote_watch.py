"""盘中行情落后检查（2026-12-10，src/daemon/quote_watch.py）：落后连续两次超过2分钟推一次，恢复连续两次推一次。"""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest

from src.daemon import quote_watch as QW

BJ = dt.timezone(dt.timedelta(hours=8))


def at(hhmm: str, day: str = "20261211") -> dt.datetime:
    return dt.datetime.strptime(day + hhmm, "%Y%m%d%H%M").replace(tzinfo=BJ)


def quotes(clock: str | None, day: str = "20261211", stale_other: str | None = None) -> dict:
    """默认全部同步更新，stale_other 用于模拟部分停更。"""
    stale_other = stale_other or clock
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
    assert QW.freshest_quote_age(quotes("14:29:58", stale_other="13:00:00"), now) == pytest.approx(2.0)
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


def test_single_fresh_cannot_clear_outage_and_partial_missing_is_detected(pushes):
    for minute in ("1425", "1426"):
        QW.quote_watch_tick(at(minute), quotes("14:20:00"))
    for minute in ("1427", "1428"):
        snapshot = quotes(f"14:{minute[2:]}:00", stale_other="14:20:00")
        assert QW.quote_watch_tick(at(minute), snapshot) == "lagging"
    assert len(pushes) == 1
    for minute in ("1429", "1430"):
        QW.quote_watch_tick(at(minute), quotes(f"14:{minute[2:]}:00"))
    assert len(pushes) == 2
    for minute in ("1431", "1432"):
        ticks = quotes(f"14:{minute[2:]}:00")
        QW.quote_watch_tick(at(minute), {c: v for c, v in ticks.items() if not c.endswith(".SZ")})
    assert len(pushes) == 3 and "深主板" in pushes[-1][1] and "创业板" in pushes[-1][1]


def test_same_batch_covers_plan_positions_and_suspension(monkeypatch, pushes, tmp_path):
    monkeypatch.setattr(QW, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(QW, "load_positions", lambda: [{"ts_code": "920222.BJ", "status": "open"}])
    monkeypatch.setattr(QW, "latest_signal_for_buy_date", lambda p, d: {
        "status": "SIGNAL_READY", "candidates": [{"ts_code": "300741.SZ"}]})
    folder = tmp_path / "reports/live_trade/combined"
    folder.mkdir(parents=True)
    (folder / "combined_planned_orders_20261211.csv").write_text("ts_code\n300977.SZ\n")
    calls = []

    def fetch(codes):
        calls.append(codes)
        row = quotes("09:35:00")
        row["920222.BJ"] = SimpleNamespace(suspended=True)
        return row
    monkeypatch.setattr(QW, "_fetch_quotes", fetch)
    QW.quote_watch_tick(at("0935"))
    QW.quote_watch_tick(at("0936"))
    assert len(calls) == 2 and {"920222.BJ", "300741.SZ", "300977.SZ"} <= set(calls[0])
    assert "停牌" in pushes[0][1] and "300977.SZ" in pushes[0][1]
