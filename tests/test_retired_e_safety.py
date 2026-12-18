"""退役 E 的过渡测试。以 301210.SZ 的旧仓日期和股数为例，价格为假数据，禁止接入柜台。"""
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from src.broker_adapter import OrderRequest
from src.broker_execution_service import IntentBrokerExecutionService
from src.daemon import buy, buy_l, buy_m, close, plans, qmt, sell, sell_pov, state
from src.live_alignment import _without_plans_on
from src.portfolio_ace_m import m_budget
from src.review_triggers import ace_slippage_stats, loss_streak_state, retired_leg_held_dates

CODE, ENTRY, EXIT, NEXT = "301210.SZ", "20261218", "20261221", "20261222"


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("离线测试不允许连接柜台或发送通知")

    for mod in (state, qmt, close, sell, sell_pov, buy, buy_l, buy_m, plans):
        for name in ("_qmt_get", "_notify"):
            if hasattr(mod, name):
                monkeypatch.setattr(mod, name, forbidden)
        if hasattr(mod, "logger"):
            monkeypatch.setattr(mod, "logger", Mock())


@pytest.fixture
def pos():
    return dict(strategy_leg="E", ts_code=CODE, name="金杨精密", shares=1000, buy_price=10.,
                buy_date=ENTRY, planned_exit_date=EXIT, order_id="auction1", status="open")


def test_recover_e_exactly_once_and_keep_frozen_exit(monkeypatch):
    store = Mock()
    intent = dict(intent_id="e1", broker_order_id="auction1", ts_code=CODE, strategy_leg="E",
                  business_date=ENTRY, signal_date="20261217", planned_exit_date=EXIT,
                  filled_qty=1000, avg_fill_price=10., metadata={"name": "金杨精密"})
    store.list_buy_intents_requiring_position_projection.return_value = [intent]
    book = []
    monkeypatch.setattr(qmt, "_trade_intent_store", lambda: store)
    monkeypatch.setattr(qmt, "_exit_account_fingerprint", lambda: "TEST")
    for mod in (state, qmt):
        monkeypatch.setattr(mod, "load_positions", lambda: deepcopy(book))
    monkeypatch.setattr(state, "save_positions", lambda rows: book.__setitem__(slice(None), deepcopy(rows)))
    monkeypatch.setattr(state, "_mark_buy_intent_position_projected", Mock())
    monkeypatch.setattr(state, "_track_execution", Mock())

    with pytest.raises(RuntimeError, match="无法唯一投影"):
        qmt._project_recovered_buy_intents([dict(ts_code=CODE, volume=900)])
    assert not book
    # 同一只旧仓由两片组成。模拟两笔独立委托，重复启动恢复不能增仓或改退出日。
    store.list_buy_intents_requiring_position_projection.return_value = [
        dict(intent, filled_qty=600),
        dict(intent, filled_qty=400, intent_id="e2", broker_order_id="pov2"),
    ]
    for _ in range(2):
        assert qmt._project_recovered_buy_intents([dict(ts_code=CODE, volume=1000)]) == 2
        assert sorted(p["shares"] for p in book) == [400, 600]
        for position in book:
            assert (position["status"], position["strategy_leg"]) == ("open", "E")
            assert (position["buy_date"], position["planned_exit_date"]) == (ENTRY, EXIT)
            assert position["planned_exit_time"] == "2026-12-21 14:55"


def test_missing_e_exit_requires_unambiguous_prior_evidence(monkeypatch):
    intent = dict(strategy_leg="E", ts_code=CODE, business_date=ENTRY, signal_date="20261217")
    items = []
    monkeypatch.setattr(qmt, "_pov_load_state", lambda: {"date": ENTRY, "items": items})
    with pytest.raises(RuntimeError, match="缺少冻结退出周期"):
        qmt._recovered_buy_exit_n_days(intent)
    items.append(dict(intent, exit_n=1))
    assert qmt._recovered_buy_exit_n_days(intent) == 1
    items.append(dict(intent, exit_n=2))
    with pytest.raises(RuntimeError, match="分歧"):
        qmt._recovered_buy_exit_n_days(intent)


def test_e_due_sale_keeps_exit_paths(monkeypatch, pos):
    config = Path(__file__).resolve().parents[1] / "config" / "config.json"
    live = json.loads(config.read_text(encoding="utf-8"))["live_trade"]
    monkeypatch.setattr(close, "load_positions", lambda: [pos])
    monkeypatch.setattr(sell, "load_positions", lambda: [pos])
    monkeypatch.setattr(close, "_exit_auction_deferred", ("", frozenset()))
    monkeypatch.setattr(close, "load_json_config", lambda path: {
        "broker_adapter_enabled": True, "qmt_enabled": True, "broker": {},
        "live_trade": {"real_order_confirm_text": "SIMULATION_ONLY"}})
    order = Mock()
    monkeypatch.setattr(sell, "_abc_place_sell_order_direct_locked", order)
    monkeypatch.setattr(close, "_wait_for_exit_close_submit_clock_guard", Mock())
    monkeypatch.setattr(close, "market_is_open", lambda: True)
    monkeypatch.setattr(close, "today_beijing", lambda: now.date())
    monkeypatch.setattr(close, "now_beijing", lambda: now)
    for now in (datetime(2026, 12, 18, 14, 55), datetime(2026, 12, 21, 9, 23),
                datetime(2026, 12, 21, 14, 54, 59)):
        close.check_and_close_positions()
        order.assert_not_called()
    now = datetime(2026, 12, 21, 14, 55)
    close.check_and_close_positions()
    order.assert_called_once()
    assert order.call_args.args[:4] == (CODE, pos["name"], 1000, pos["order_id"])
    assert order.call_args.args[-1] == "E"
    close._wait_for_exit_close_submit_clock_guard.assert_called_once()
    assert "E" not in state._PRE_OPEN_TAKEPROFIT_EXCLUDED_LEGS
    manual = dict(pos, manual_exit_only=True)
    assert sell_pov._exit_pov_due_positions([pos, manual], EXIT, live) == [pos]
    assert close._due_positions_for_close_handoff(EXIT, [pos, manual]) == [pos]
    assert sell._local_exit_quantities(CODE, ENTRY) == (0, 1000)
    pos.update(status="sell_pending", shares=400)
    assert sell._local_exit_quantities(CODE, EXIT) == (400, 400)
    assert not sell_pov._exit_pov_due_positions([pos], EXIT, live)
    assert close._due_positions_for_close_handoff(EXIT, [pos]) == [pos]
    # 原单卖出 600，重试仍须依赖账本。尚在场的 400 股不能重复覆盖，撤单确认后才可补。
    monkeypatch.setattr(sell, "_ensure_exit_batch", Mock(return_value={"target_qty": 1000, "non_target_floor": 0}))
    for reserved, expected in [(400, 0), (0, 400)]:
        monkeypatch.setattr(sell, "_exit_commitments_by_code", Mock(return_value=(600, reserved, 0)))
        assert sell._safe_new_exit_order_quantity(
            CODE, requested_qty=1000, broker_total=400, broker_can_use=400, orders=[],
            trade_date=EXIT, log=Mock(), phase="收盘交接") == expected
    pos["status"] = "closed"
    close.check_and_close_positions()
    order.assert_called_once()


@pytest.mark.parametrize("status", ["open", "sell_pending"])
def test_e_blocks_ac_and_m_until_sold_l_avoids_same_symbol(monkeypatch, pos, status):
    pos["status"] = status
    broker = [SimpleNamespace(ts_code=CODE, volume=1000, market_value=10000.)]
    for mod in (state, plans, buy_m, buy_l):
        monkeypatch.setattr(mod, "load_positions", lambda: [pos])
    for mod in (buy_m, buy_l):
        monkeypatch.setattr(mod, "read_cached_combined_decisions", lambda: None)
        monkeypatch.setattr(mod, "load_pending_buys", lambda: [])
    monkeypatch.setattr(buy_l, "_locked_ac_allocation", lambda *a, **kw: None)
    assert plans.has_open_local_position("ACE")
    assert qmt._broker_has_preexisting_strategy_position(broker, EXIT, family="ACE")
    ctx = buy_m._m_ace_context(EXIT, broker, 100000.)
    assert ctx["active"] and CODE in ctx["codes"] and ctx["ace_value"] == 10000.
    assert m_budget(total_asset=100000., available_cash=90000., ace_active_today=ctx["active"],
                    ace_value=ctx["ace_value"], ace_unfilled_target=ctx["reserve"],
                    cash_buffer=0, framework="ace_m_l")["amount"] == 0
    ctx = buy_l._l_context(EXIT, broker, 100000., 1.)
    assert CODE in ctx["avoid"] and ctx["ace_value"] == 10000. and ctx["reserve"] == 0
    pos["status"] = "closed"
    assert not plans.has_open_local_position("ACE")
    assert not qmt._broker_has_preexisting_strategy_position([], NEXT, family="ACE")


def test_old_plans_retries_and_pov_cannot_reopen_e(monkeypatch, pos):
    for action in ("ALLOW_E_BUY", "ALLOW_ABC_BUY_PREVIEW"):
        rows = pd.DataFrame([dict(pos, side="BUY", action=action)])
        assert not plans.has_combined_action(rows, action)
        assert not plans._combined_open_action_for_current_mode(rows)
    rows = pd.DataFrame([dict(pos, side="BUY"), dict(pos, side="SELL"),
                         dict(pos, side="BUY", strategy_leg="A")])
    assert plans._exclude_retired_buy_orders(rows).index.tolist() == [1, 2]
    assert buy._resubmit_premarket_buy(pos, {}, {}) is None
    done = Mock()
    monkeypatch.setattr(buy, "_pov_finalize_item", done)
    buy._pov_execute_slice(pos, {}, .2, .4, .02, EXIT, Mock())
    done.assert_called_once()


@pytest.mark.parametrize("leg,remark", [("E", ""), ("E2", ""), ("", "A_SYSTEM_E"), ("", "E策略")])
def test_broker_boundary_blocks_retired_entry_only(leg, remark):
    service = object.__new__(IntentBrokerExecutionService)
    service.account_fingerprint_provider = lambda: "TEST"
    fields = dict(ts_code=CODE, broker_code=CODE, quantity=1000, price_type="LIMIT", price=10.,
                  business_date=EXIT, source_key="test", strategy_name="A_SYSTEM")
    with pytest.raises(RuntimeError, match="拒绝新买入"):
        service._intent_spec(OrderRequest(**fields, side="BUY", strategy_leg=leg, remark=remark))
    assert service._intent_spec(OrderRequest(**fields, side="SELL", strategy_leg="E", remark="")).strategy_leg == "E"


@pytest.mark.parametrize("a_sell,e_sell,expected", [(11., 9., 1.), (9., 11., .3)])
def test_retired_e_cannot_create_or_cancel_a_streak_or_skew_slippage(monkeypatch, a_sell, e_sell, expected):
    closed = [
        ("A", "000001.SZ", "20261211", "20261214", a_sell),
        ("L", "000002.SZ", "20261215", "20261216", 9.),
        ("E", CODE, ENTRY, EXIT, e_sell),
    ]
    positions = [dict(strategy_leg=leg, ts_code=code, buy_date=entry, sell_date=exit_day, status="closed",
                      buy_price=10., shares=1000, sell_price=price) for leg, code, entry, exit_day, price in closed]
    monkeypatch.setattr(state, "load_positions", lambda: positions)
    config = {"portfolio_framework": "ace_m_l", "analysis": {"stamp_tax_schedule": [
        {"start_date": "19000101", "end_date": "99991231", "rate": .0005}]}}
    actual = plans.loss_streak_multiplier_for(NEXT, config)
    fills = pd.DataFrame([dict(strategy_leg=leg, ts_code=code, entry_date=entry, exit_date=exit_day,
                               net_return=price / 10 - 1, execution_status="已平仓", entry_vwap=10.,
                               benchmark_open=10., exit_vwap=price, benchmark_close=price,
                               total_slippage_bps=1000 if leg == "E" else 20)
                          for leg, code, entry, exit_day, price in closed])
    daily = loss_streak_state(fills)
    assert daily["multiplier"] == actual == expected
    assert [trade["leg"] for trade in daily["recent"]] == ["A", "L"]
    stats = ace_slippage_stats(fills, start="20261112", trades=1, limit_pct=1.)
    assert stats["completed"] == 1 and stats["average_pct"] == pytest.approx(.2) and not stats["triggered"]


@pytest.mark.parametrize("status,blocked", [("已平仓", {EXIT}), ("持仓中", {EXIT, NEXT}), ("平仓中", {EXIT, NEXT})])
def test_alignment_blocks_ac_through_actual_e_exit_day(status, blocked):
    dates = [ENTRY, EXIT, NEXT]
    fills = pd.DataFrame([dict(strategy_leg="E", ts_code=CODE, entry_date=ENTRY,
                               exit_date=EXIT, execution_status=status)])
    occupied = retired_leg_held_dates(fills, dates)
    assert occupied == blocked
    shadow = {"legs": {leg: pd.DataFrame({"action_date": dates}) for leg in ("A", "C")}}
    replay = _without_plans_on(shadow, occupied)
    for leg in ("A", "C"):
        assert replay["legs"][leg].action_date.tolist() == [day for day in dates if day not in blocked]
        assert shadow["legs"][leg].action_date.tolist() == dates
