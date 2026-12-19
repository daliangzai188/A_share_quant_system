"""M/L 竞价可能因预算限价落空。真实订单终态与成本确认前不得再买。"""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.daemon import buy_l, buy_m, orders
from tests.daemon_testing import patch_daemon
from tests.test_ml_execution import AUCTION, DAY, POV, RESULT
from tests import test_ace_m_l_execution as execution


def report(n=0, price=0.0, terminal=False, status=-1):
    return SimpleNamespace(filled_qty=n, avg_price=price, is_terminal=terminal, status_code=status)


@pytest.fixture(params=["L", "M"])
def auction(request, monkeypatch):
    case = execution.LExecutionTests()
    case.setUp()
    request.addfinalizer(case.tearDown)
    adapter = case._adapter(open_price=11.60, last=11.55)
    monkeypatch.setattr(orders, "time", SimpleNamespace(sleep=Mock()))
    if request.param == "L":
        submit, confirm = buy_l.job_l_premarket_buy, buy_l.job_l_after_auction
        load, run, finish = buy_l._l_load_state, buy_l._l_pov_round, buy_l._l_pov_finalize
    else:
        case.signal = None
        submit, confirm = buy_m.job_m_premarket_buy, buy_m.job_m_after_auction
        load, run, finish = buy_m._m_load_state, buy_m._m_pov_round, buy_m._m_pov_finalize
    case._run(submit, adapter, now=AUCTION)
    assert len(adapter.orders) == 1 and adapter.orders[0].price < 11.60
    case._run(confirm, adapter, now=RESULT)
    assert not adapter.cancelled
    state = case._run(load, adapter, now=POV)
    item = state["items"][0]
    assert item["stage"] == "auction" and item["auction_order_id"] == "oid1"

    def one_slice():
        def execute():
            with patch_daemon("_confirm_fill", side_effect=lambda *a, **k: report(a[2], 11.55, True, 56)):
                run(state, {}, case.config, DAY)
        case._run(execute, adapter, now=POV)

    def close(notify):
        def execute():
            with patch_daemon("_notify", notify):
                finish(state, "10:30收口")
        case._run(execute, adapter, now=POV.replace(hour=10, minute=30))

    return case, adapter, item, one_slice, close


def test_unconfirmed_cancel_or_lookup_error_never_adds_an_order(auction):
    case, adapter, item, run, finish = auction
    run()
    assert adapter.cancelled == ["oid1"]
    assert item["stage"] == "auction" and len(adapter.orders) == 1
    adapter.get_order_fill = Mock(side_effect=RuntimeError("查询失败"))
    run()
    assert not case.recorded and item["stage"] == "auction" and len(adapter.orders) == 1
    notify = Mock()
    finish(notify)
    finish(notify)
    notify.assert_called_once()
    assert "待核对" in notify.call_args.args[1]
    assert not item.get("finalized")  # 未确认的预留不能释放给另一只股票


@pytest.mark.parametrize("late", [report(0, 0, True, 56), report(0, 0, True, 53), report(100, 0, True, 53)])
def test_terminal_report_without_consistent_fills_cannot_be_treated_as_zero(auction, late):
    case, adapter, item, run, _ = auction
    adapter.fills["oid1"] = [late]
    run()
    assert not case.recorded and len(adapter.orders) == 1 and item["stage"] == "auction"
    adapter.fills["oid1"] = [report(0, 0, True, 54)]
    run()
    assert len(adapter.orders) == 1 and item["stage"] == "auction"


@pytest.mark.parametrize("filled", [0, 700])
def test_approved_cancel_then_only_buy_remaining_budget(auction, filled):
    case, adapter, item, run, _ = auction
    adapter.fills["oid1"] = [report(), report(filled, 11.25 if filled else 0, True, 53 if filled else 54)]
    run()
    assert adapter.cancelled == ["oid1"] and len(adapter.orders) == 2
    original, pov = adapter.orders
    assert original.ts_code == pov.ts_code
    assert pov.price <= 11.83 and pov.quantity > 0  # 追价保护按开盘价 11.60，非原单最后成交均价
    assert item["open_price"] == pytest.approx(11.60)
    assert item.get("auction_cost", 0.0) == 11.25 * filled
    assert pov.quantity * pov.price + 11.25 * filled <= item["target_amount"] + 1e-6
    assert [r["shares"] for r in case.recorded] == ([filled] if filled else [])


@pytest.mark.parametrize("field", ["traded_volume", "m_nVolumeTraded"])
def test_partial_cancel_waits_for_all_deals_and_preserves_seen_quantity(auction, field):
    case, adapter, item, run, _ = auction
    delayed = report(100, 11.20, True, 53)
    delayed.raw = {field: 700}
    adapter.fills["oid1"] = [delayed]
    run()
    assert len(adapter.orders) == 1 and not case.recorded
    assert item["stage"] == "auction" and item["auction_seen_qty"] == 700
    # 缺席的委托字段不能让下一次只回报 100 股的查询绕过已见的 700 股。
    adapter.fills["oid1"] = [report(100, 11.20, True, 53)]
    run()
    assert len(adapter.orders) == 1 and not case.recorded
    complete = report(700, 11.25, True, 53)
    complete.raw = {field: 700}
    adapter.fills["oid1"] = [complete]
    run()
    assert item["auction_cost"] == 7875 and [r["shares"] for r in case.recorded] == [700]
    assert len(adapter.orders) == 2
    pov = adapter.orders[1]
    assert pov.quantity * pov.price + item["auction_cost"] <= item["target_amount"] + 1e-6


@pytest.mark.parametrize("raw_volume", [100, -1, 700.5, "未知"])
def test_terminal_stale_or_invalid_order_quantity_cannot_release_cash(auction, raw_volume):
    case, adapter, item, run, _ = auction
    response = report(700, 11.25, True, 53)
    response.raw = {"traded_volume": raw_volume}
    adapter.fills["oid1"] = [response]
    run()
    assert len(adapter.orders) == 1 and not case.recorded and item["stage"] == "auction"


def test_active_partial_is_recorded_once_even_if_all_later_queries_fail(auction):
    case, adapter, item, run, finish = auction
    partial = report(100, 11.20, False, 55)
    partial.raw = {"traded_volume": 100}
    adapter.fills["oid1"] = [partial, partial]
    run()
    assert item["stage"] == "auction" and item["auction_cost"] == 1120
    assert [r["shares"] for r in case.recorded] == [100]
    adapter.get_order_fill = Mock(side_effect=RuntimeError("查询失败"))
    finish(Mock())
    assert item["stage"] == "auction" and not item.get("finalized")
    assert [r["shares"] for r in case.recorded] == [100]
    assert len(adapter.orders) == 1 and len(adapter.cancelled) == 1


def test_close_rechecks_late_deals_without_another_order_or_cancel(auction):
    case, adapter, item, _, finish = auction
    adapter.fills["oid1"] = [report(100, 11.20, False, 55)]
    notify = Mock()
    finish(notify)
    assert not item.get("finalized") and item.get("auction_close_warned")
    assert [r["shares"] for r in case.recorded] == [100]
    adapter.fills["oid1"] = [report(700, 11.25, True, 53)]
    finish(notify)
    assert item.get("finalized") and item["auction_cost"] == 7875
    assert [r["shares"] for r in case.recorded] == [100, 700]
    assert {r["order_id"] for r in case.recorded} == {"oid1"}
    assert len(adapter.orders) == 1 and not adapter.cancelled


def test_m_counts_only_remaining_shares_as_frozen_on_active_l_auction(auction):
    case, adapter, item, _, _ = auction
    if case.signal is None:
        # 用同一测试夹具的 M 分支核对无 L 委托时也不会虚增冻结额。
        commitment = case._run(lambda: buy_l.l_commitment_for_m(DAY, []), adapter, now=POV)
        assert commitment["frozen"] == 0
        return
    item.update(auction_seen_qty=700, auction_filled_qty=700, auction_cost=7875)
    state = {"date": DAY, "items": [item]}
    case._run(lambda: buy_l._l_save_state(state), adapter, now=POV)
    commitment = case._run(lambda: buy_l.l_commitment_for_m(DAY, []), adapter, now=POV)
    assert commitment["frozen"] == pytest.approx((item["auction_qty"] - 700) * item["auction_price"])
    assert commitment["unfilled"] == pytest.approx(item["target_amount"] - 7875)
