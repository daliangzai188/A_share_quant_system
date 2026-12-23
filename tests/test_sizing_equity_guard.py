"""开仓定仓前核对总资产（2026-12-23）：券商读数错误时不多买、也不漏开。只用临时文件和替身。

12-04 23:23 总资产读成过0（实际18.34万），12-22 晚上读成过8.19万（实际19.76万）；两次都在晚上，没影响开仓。
"""
import csv
import datetime
import inspect
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.broker_adapter import AccountSnapshot, PositionSnapshot
from src.daemon import buy, buy_l, buy_m, jobs, qmt

TODAY = "20261223"
LAST = 197594.07


@pytest.fixture
def desk(tmp_path, monkeypatch):
    path = tmp_path / "account_daily.csv"
    path.write_text("date,total_asset\n20261221,192876.51\n20261222,197594.07\n", encoding="utf-8-sig")
    monkeypatch.setattr(qmt, "ACCOUNT_DAILY_PATH", path)
    monkeypatch.setattr(qmt, "_sizing_equity_alerts", set())
    monkeypatch.setattr(qmt, "_ASSET_SANITY_ALERT_DAY", "")
    push, sync_push = Mock(return_value=True), Mock(return_value=True)
    monkeypatch.setattr(qmt, "_notify_async", push)
    monkeypatch.setattr(qmt, "_notify", sync_push)
    return SimpleNamespace(path=path, push=push, sync_push=sync_push)


def snapshot(total, cash=50000.0, frozen=0.0):
    # 必须用真实的账户快照（只读）：替身对象能随便改写，测不出改写报错。
    return AccountSnapshot(account_id="x", cash=cash, available_cash=cash, total_asset=total, frozen_cash=frozen)


def held(value, code="688137.SH"):
    return PositionSnapshot(account_id="x", ts_code=code, broker_code=code, volume=100, can_use_volume=100, market_value=value)


def sized(total, positions=(), day=TODAY, **money):
    account = snapshot(total, **money)
    checked = qmt.guard_sizing_equity(account, list(positions), day)
    assert checked.available_cash == account.available_cash and checked.frozen_cash == account.frozen_cash
    assert account.total_asset is total or account.total_asset == total      # 原快照不动，收盘记账不受影响
    return checked.total_asset


@pytest.mark.parametrize("total", [LAST, LAST * 1.3, LAST * 0.7])
def test_normal_moves_change_nothing(desk, total):
    assert sized(total) == total
    assert sized(total, cash=39525.53) == total      # 刚买入时持仓列表会晚一拍（12-21 09:35），总资产正常就不重算
    desk.push.assert_not_called()


def test_too_large_reading_uses_last_close_and_warns_once(desk):
    assert sized(395188.0) == LAST
    assert sized(395188.0) == LAST                   # 同一天各策略、重试都按同一个数
    desk.push.assert_called_once()
    assert "按收盘记录算仓位" in desk.push.call_args.args[2]


@pytest.mark.parametrize("total", [0.0, 81900.0, float("nan"), -1.0])
def test_low_or_zero_reading_is_rebuilt_from_cash_and_positions(desk, total):
    # 可用15.81万＋市值2.52万，和收盘记录对得上：按重算的数定仓，不再把额度算成0或算少一半
    assert sized(total, [held(25200.0)], cash=158100.0) == pytest.approx(183300.0)
    assert "和收盘记录对得上" in desk.push.call_args.args[2]


def test_cash_frozen_by_an_earlier_order_counts(desk):
    # 09:20 A 的预挂单冻结了资金，L 接着定仓：不算冻结资金就对不上，会少买
    assert sized(0.0, [held(20000.0)], cash=20000.0, frozen=150000.0) == pytest.approx(190000.0)


def test_rebuilt_equity_never_exceeds_the_last_close(desk):
    assert sized(0.0, [held(100000.0)], cash=120000.0) == LAST


def test_low_reading_that_nothing_confirms_keeps_the_smaller_number(desk):
    assert sized(81900.0, cash=81900.0) == 81900.0       # 当天出金：总资产和现金一起变小，照用
    assert "可能买得偏少" in desk.push.call_args.args[2]


def test_zero_reading_without_confirmation_uses_cash_and_positions(desk):
    assert sized(0.0, [held(20000.0)], cash=30000.0) == pytest.approx(50000.0)
    assert sized(0.0, [held(300000.0)], cash=100000.0) == LAST
    desk.push.assert_called_once()                        # 同一种情况一天只推一次


def test_nothing_readable_stays_zero_and_says_so(desk):
    assert sized(0.0, cash=0.0) == 0.0
    assert sized(float("nan"), cash=0.0) == 0.0
    assert "开不了仓" in desk.push.call_args.args[2]


def test_a_worse_problem_later_the_same_day_is_still_pushed(desk):
    sized(0.0, [held(25200.0)], cash=158100.0)
    sized(0.0, cash=0.0)
    assert desk.push.call_count == 2


@pytest.mark.parametrize("text", ["", "date,total_asset\n", "date,total_asset\n20261222,坏\n", "date,total_asset\n20261222,0\n",
                                  "date,total_asset\n20261201,197594.07\n", "date,total_asset\n20261223,197594.07\n"])
def test_missing_broken_stale_or_same_day_record_never_blocks(desk, text):
    desk.path.write_text(text, encoding="utf-8-sig")
    assert sized(395188.0) == 395188.0
    desk.path.unlink()
    assert sized(395188.0) == 395188.0
    desk.push.assert_not_called()


def test_zero_reading_without_any_record_to_check_stays_closed(desk):
    desk.path.unlink()
    assert sized(0.0, [held(25200.0)], cash=158100.0) == 0.0      # 核对不了就不开仓，和以前一样
    assert "没法核对" in desk.push.call_args.args[2] and "开不了仓" in desk.push.call_args.args[2]


def test_every_sizing_entry_uses_the_guard():
    sources = {m: inspect.getsource(m) for m in (buy, buy_l, buy_m, jobs)}
    assert [sources[m].count("account = guard_sizing_equity(account, ") for m in (buy, buy_l, buy_m, jobs)] == [4, 2, 1, 1]


def test_m_sizing_really_uses_the_corrected_equity(desk, monkeypatch):
    account = snapshot(395188.0)
    adapter = SimpleNamespace(query_account=lambda: account, query_positions=lambda: [], get_full_tick=lambda codes: {})
    monkeypatch.setattr(buy_m, "_qmt_get", lambda cfg: adapter)
    monkeypatch.setattr(buy_m, "_m_framework_extras", lambda *a, total_asset, **k: {"l_revision": None, "seen": total_asset})
    monkeypatch.setattr(buy_m, "framework_from_config", lambda cfg: "ace_m")
    got, _, _, extras = buy_m._m_sizing_snapshot({}, {}, TODAY)
    assert got.total_asset == extras["seen"] == LAST


def test_ac_refill_slice_uses_the_corrected_equity(desk, monkeypatch):
    """A/C 每片补仓按当时总资产算硬顶：读成8.19万时，83%仓位会被误判超过硬顶、误停补仓并打电话。"""
    adapter = SimpleNamespace(query_account=lambda: snapshot(81900.0, cash=40000.0), query_positions=lambda: [held(150000.0)],
                              get_full_tick=lambda codes: {"688137.SH": SimpleNamespace(last_price=1.0)})
    monkeypatch.setattr(buy, "_qmt_get", lambda cfg: adapter)
    monkeypatch.setattr(buy, "today_beijing", lambda: datetime.date(2026, 12, 23))
    monkeypatch.setattr(buy, "_read_pov_snapshot", lambda read, deadline: read())
    _, account, positions = buy._read_ac_pov_snapshot({}, "688137.SH", "09:40:10")
    assert account.total_asset == pytest.approx(190000.0) and positions[0].market_value == 150000.0


# —— 每分钟账户心跳用的校验：以前给只读快照赋值报错后静默返回，既没改也没推送 ——

def test_heartbeat_snapshot_is_really_corrected_and_reported(desk, monkeypatch):
    monkeypatch.setattr(qmt, "_strategy_identity_aliases", lambda **kwargs: set())
    adapter = SimpleNamespace(query_account=lambda: snapshot(0.0, cash=158100.0), query_positions=lambda: [held(25200.0)])
    account, _ = qmt._qmt_query_account_positions(adapter)
    assert account.total_asset == pytest.approx(183300.0)
    assert "已改用18.33万" in desk.sync_push.call_args.args[2]


def test_closing_record_keeps_the_corrected_number(desk, monkeypatch):
    """收盘后写进账户记录的数就是第二天的核对基准，不能把读错的数写进去。"""
    monkeypatch.setattr(qmt, "_strategy_identity_aliases", lambda **kwargs: set())
    monkeypatch.setattr(qmt, "_account_daily_done", "")
    monkeypatch.setattr(qmt, "_framework_is_ace_m_l", lambda: True)
    monkeypatch.setattr(qmt, "_strategy_only_market_value", lambda positions, family: 25200.0 if family == "ACE" else 0.0)
    monkeypatch.setattr(qmt, "is_trade_day", lambda day: True)
    monkeypatch.setattr(qmt, "now_beijing", lambda: datetime.datetime(2026, 12, 23, 15, 5, 30))
    positions = [held(25200.0)]
    account = qmt._sanitize_account_snapshot(snapshot(0.0, cash=158100.0), positions)
    qmt._record_account_daily(account, positions)
    rows = list(csv.DictReader(desk.path.open(encoding="utf-8-sig")))
    assert rows[-1]["date"] == TODAY and float(rows[-1]["total_asset"]) == pytest.approx(183300.0)
