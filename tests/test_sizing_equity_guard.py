"""开仓定仓前把总资产和最近一次收盘记录比，防止券商读数错误时买得过多。只用临时文件和替身。"""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.broker_adapter import AccountSnapshot
from src.daemon import buy, buy_l, buy_m, jobs, qmt

TODAY = "20261223"


@pytest.fixture
def desk(tmp_path, monkeypatch):
    path = tmp_path / "account_daily.csv"
    path.write_text("date,total_asset\n20261221,192876.51\n20261222,197594.07\n", encoding="utf-8-sig")
    monkeypatch.setattr(qmt, "ACCOUNT_DAILY_PATH", path)
    monkeypatch.setattr(qmt, "_sizing_equity_alert_day", "")
    push = Mock(return_value=True)
    monkeypatch.setattr(qmt, "_notify_async", push)
    return SimpleNamespace(path=path, push=push)


def sized(total, day=TODAY):
    # 必须用真实的账户快照（只读）：替身对象能随便改写，测不出改写报错。
    account = AccountSnapshot(account_id="x", cash=50000.0, available_cash=50000.0, total_asset=total, market_value=0.0)
    checked = qmt.guard_sizing_equity(account, day)
    assert checked.available_cash == 50000.0
    assert account.total_asset == total          # 原快照不动，收盘记账不受影响
    return checked.total_asset


@pytest.mark.parametrize("total", [197594.07, 197594.07 * 1.3, 197594.07 * 0.7])
def test_normal_moves_change_nothing(desk, total):
    assert sized(total) == total
    desk.push.assert_not_called()


def test_too_large_reading_uses_last_close_and_warns_once(desk):
    assert sized(395188.0) == 197594.07
    assert sized(395188.0) == 197594.07          # 同一天各策略、重试都按同一个数
    desk.push.assert_called_once()
    assert "按收盘记录算仓位" in desk.push.call_args.args[2]


def test_too_small_reading_is_kept_but_reported(desk):
    assert sized(81900.0) == 81900.0
    assert "可能买得偏少" in desk.push.call_args.args[2]


@pytest.mark.parametrize("text", ["", "date,total_asset\n", "date,total_asset\n20261222,坏\n", "date,total_asset\n20261222,0\n",
                                  "date,total_asset\n20261201,197594.07\n", "date,total_asset\n20261223,197594.07\n"])
def test_missing_broken_stale_or_same_day_record_never_blocks(desk, text):
    desk.path.write_text(text, encoding="utf-8-sig")
    assert sized(395188.0) == 395188.0
    desk.path.unlink()
    assert sized(395188.0) == 395188.0
    desk.push.assert_not_called()


def test_every_sizing_entry_uses_the_guard():
    import inspect
    sources = {m: inspect.getsource(m) for m in (buy, buy_l, buy_m, jobs)}
    assert [sources[m].count("guard_sizing_equity(adapter.query_account()") for m in (buy, buy_l, buy_m, jobs)] == [3, 2, 1, 1]


def test_m_sizing_really_uses_the_corrected_equity(desk, monkeypatch):
    account = AccountSnapshot(account_id="x", cash=50000.0, available_cash=50000.0, total_asset=395188.0, market_value=0.0)
    adapter = SimpleNamespace(query_account=lambda: account, query_positions=lambda: [], get_full_tick=lambda codes: {})
    monkeypatch.setattr(buy_m, "_qmt_get", lambda cfg: adapter)
    monkeypatch.setattr(buy_m, "_m_framework_extras", lambda *a, total_asset, **k: {"l_revision": None, "seen": total_asset})
    monkeypatch.setattr(buy_m, "framework_from_config", lambda cfg: "ace_m")
    got, _, _, extras = buy_m._m_sizing_snapshot({}, {}, TODAY)
    assert got.total_asset == extras["seen"] == 197594.07
