"""守护进程只展示在用的ACE决策路径，退役策略仅做旧仓和在途委托核对。"""
from __future__ import annotations

import datetime as dt
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest

from src.daemon import reports

SIGNAL_DAY = "20261120"
TAG = " ◄―本次路径"


@pytest.fixture
def chain(tmp_path, monkeypatch):
    env = SimpleNamespace(mode="REDUCED", positions=[], log=Mock())
    now = dt.datetime(2026, 11, 23, 8, 50)
    for name, value in {
        "PROJECT_ROOT": tmp_path,
        "_last_final_plan": None,
        "logger": Mock(return_value=env.log),
        "load_positions": lambda: deepcopy(env.positions),
        "_is_recent_auto_ghost_clear": lambda *_args, **_kwargs: False,
        "now_beijing": lambda: now,
        "today_beijing": lambda: now.date(),
        "next_n_trade_days": lambda *_args, **_kwargs: dt.date(2026, 11, 23),
        "_ace_gate_mode_for": lambda *_args, **_kwargs: env.mode,
        "_equity_curve_stop_block_reason": lambda *_args, **_kwargs: "",
        "_new_buy_execution_gate": lambda: (True, ""),
        "_live_plan_sizing": lambda *_args, **_kwargs: None,
        "_load_e_signal_for_signal_date": lambda _day: None,
        "_load_readonly_candidate_for_broadcast": lambda *_args: (None, ""),
        "_ordinary_open_plan_expired": lambda *_args: False,
    }.items():
        monkeypatch.setattr(reports, name, value)

    def orders(leg=None):
        path = tmp_path / "reports/paper_trade/ab_filtered_daily_ops" / f"test_{SIGNAL_DAY}_planned_orders.csv"
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [{"signal_date": SIGNAL_DAY, "side": "BUY", "strategy_leg": leg, "ts_code": "002173.SZ",
                 "name": "测试股", "round_lot_shares": 100, "reference_price": 10.0}] if leg else []
        pd.DataFrame(rows, columns=["signal_date", "side", "strategy_leg", "ts_code", "name",
                                    "round_lot_shares", "reference_price"]).to_csv(path, index=False)

    def run():
        env.log.reset_mock()
        reports._log_decision_chain_summary(SIGNAL_DAY)
        env.log.warning.assert_not_called()
        assert "D盘中" not in str(env.log.info.call_args)
        assert "d_notice" not in reports._last_final_plan
        message = str(env.log.info.call_args.args[0])
        return message.splitlines()

    env.orders, env.run = orders, run
    orders()
    yield env


def _line(lines, head):
    found = [line for line in lines if head in line]
    assert len(found) == 1, (head, lines)
    return found[0]


def _tagged(lines):
    return [line for line in lines if TAG in line]


def test_ace_plan_marks_step_one(chain):
    chain.orders("C")
    lines = chain.run()
    assert _tagged(lines) == ["┃   ├─ 是 → 按A>C>E取首个计划执行" + TAG]


def test_ace_holding_marks_step_zero(chain):
    chain.positions = [{"strategy_leg": "A", "status": "open", "ts_code": "000001.SZ", "shares": 100}]
    lines = chain.run()
    assert _tagged(lines) == ["┃   ├─ 是 → ACE不开新仓，确认实际清仓后再等待下一候选" + TAG]


@pytest.mark.parametrize("mode", ["FULL", "REDUCED", "BLOCKED"])
@pytest.mark.parametrize("held", [None, "M", "L"])
def test_empty_plan_never_opens_an_intraday_branch(chain, mode, held):
    chain.mode = mode
    if held:
        chain.positions = [{"strategy_leg": held, "status": "open", "ts_code": "300001.SZ", "shares": 100}]
    lines = chain.run()
    assert _tagged(lines) == ["┃   └─ 否 → ACE不开新仓" + TAG]
    assert _line(lines, "★") == "┃ ★ 今日A/C/E均无开仓计划"


def test_legacy_holding_blocks_ace_and_does_not_appear_as_a_candidate(chain):
    chain.orders("A")
    chain.positions = [{"strategy_leg": "D", "status": "open", "ts_code": "000001.SZ", "shares": 100}]
    assert _tagged(chain.run()) == ["┃   ├─ 是 → ACE不开新仓，确认实际清仓后再等待下一候选" + TAG]


def test_legacy_queue_cannot_resubmit_or_top_up(monkeypatch):
    from src.daemon import buy

    broker = Mock(side_effect=AssertionError("旧委托禁止重新买入"))
    finalize = Mock()
    monkeypatch.setattr(buy, "_qmt_get", broker)
    monkeypatch.setattr(buy, "_pov_finalize_item", finalize)
    item = {"strategy_leg": "D", "ts_code": "000001.SZ", "qty": 100, "filled_qty": 20}
    assert buy._resubmit_premarket_buy(item, {}, {}) is None
    buy._pov_execute_slice(item, {}, 0.1, 0.18, 0.02, "20261215", Mock())
    finalize.assert_called_once()
    assert finalize.call_args.args[0]["filled_qty"] == 20
    broker.assert_not_called()


def test_legacy_pending_partial_fill_is_reconciled_not_replaced(monkeypatch):
    from src.daemon import buy

    record, remove, retry = Mock(), Mock(), Mock()
    pending = [{"strategy_leg": "D", "ts_code": "000001.SZ", "qty": 200, "order_id": "old"}]
    for name, value in {
        "load_pending_buys": Mock(side_effect=[pending, []]),
        "load_json_config": Mock(return_value={}),
        "_confirm_fill": Mock(return_value=SimpleNamespace(is_terminal=True, filled_qty=100, avg_price=10.0)),
        "_record_live_buy": record, "_notify": Mock(), "_replace_pending_buy_order": remove,
        "_resubmit_premarket_buy": retry,
    }.items():
        monkeypatch.setattr(buy, name, value)
    buy.confirm_pending_premarket_buys()
    assert record.call_args.kwargs["strategy_leg"] == "D"
    assert record.call_args.kwargs["shares"] == 100
    remove.assert_called_once_with("old", None)
    retry.assert_not_called()


def test_legacy_plan_cannot_trigger_delayed_buy_after_restart(monkeypatch):
    from src.daemon import jobs, buy

    retry = Mock()
    decisions = pd.DataFrame([{"strategy_leg": " d ", "action": "ALLOW_E_BUY", "ts_code": "000002.SZ"}])
    for name, value in {
        "now_beijing": lambda: dt.datetime(2026, 11, 23, 10),
        "is_trade_day": lambda _day: True, "load_pending_buys": lambda: [],
        "_pov_active_today": lambda: False, "_e_retry_running": lambda: False,
        "read_cached_combined_decisions": lambda: (decisions, None),
        "_start_e_retry_thread": retry, "logger": Mock(return_value=Mock()),
    }.items():
        monkeypatch.setattr(jobs, name, value)
    jobs.startup_catchup_opening_buy()
    retry.assert_not_called()
    assert buy._get_e_buy_ts_codes(decisions) == []
    decisions.loc[1] = ["E", "ALLOW_E_BUY", "000001.SZ"]
    jobs.startup_catchup_opening_buy()
    retry.assert_called_once()
    assert buy._get_e_buy_ts_codes(decisions) == ["000001.SZ"]


def test_legacy_plan_is_not_presented_as_a(chain, monkeypatch):
    sizing = Mock()
    monkeypatch.setattr(reports, "load_json_config", lambda _: {})
    monkeypatch.setattr(reports, "_live_plan_sizing", sizing)
    orders = pd.DataFrame([{"strategy_leg": "D", "round_lot_shares": 100, "reference_price": 10.0,
                            "ts_code": "000002.SZ", "name": "旧策略标的"}])
    reports._log_final_decision_summary(SIGNAL_DAY, "20261123", orders)
    assert "A/C/E均无开仓计划" in str(chain.log.info.call_args)
    assert "旧策略标的" not in str(chain.log.info.call_args)
    sizing.assert_not_called()


@pytest.mark.parametrize("live", [False, True])
def test_legacy_preview_never_records_or_submits_a_new_buy(monkeypatch, tmp_path, live):
    from src.daemon import buy, plans

    path = tmp_path / "legacy.csv"
    legacy = {"strategy_leg": " d ", "side": "BUY", "ts_code": "000009.SZ"}
    pd.DataFrame([legacy]).to_csv(path, index=False)
    record, submit = Mock(), Mock()
    monkeypatch.setattr(buy, "load_json_config", lambda _: {"qmt_enabled": live, "broker_adapter_enabled": live})
    monkeypatch.setattr(buy, "record_buy", record)
    monkeypatch.setattr(buy, "_execute_orders_inprocess", submit)
    assert not buy.handle_combined_order_preview(path, "旧计划", allowed_sides={"BUY"})
    record.assert_not_called()
    submit.assert_not_called()
    active = dict(legacy, strategy_leg="A")
    sell = dict(legacy, side="SELL")
    assert plans._exclude_retired_buy_orders(pd.DataFrame([legacy, active, sell])).to_dict("records") == [active, sell]


@pytest.mark.parametrize("terminal", [True, False])
def test_legacy_order_monitor_reconciles_but_never_replaces_a_reject(monkeypatch, terminal):
    from src.daemon import buy

    pending = [{"strategy_leg": "D", "ts_code": "000001.SZ", "order_id": "old"}]
    adapter, remove, retry = Mock(), Mock(), Mock()
    adapter.get_order_fill.return_value = SimpleNamespace(is_terminal=terminal, filled_qty=0)
    for name, value in {
        "now_beijing": lambda: dt.datetime(2026, 11, 23, 9, 21),
        "load_pending_buys": Mock(side_effect=[pending, []]), "load_json_config": lambda _: {},
        "_qmt_get": lambda _: adapter, "_resubmit_premarket_buy": retry, "_replace_pending_buy_order": remove,
        "time": SimpleNamespace(sleep=Mock()),
    }.items():
        monkeypatch.setattr(buy, name, value)
    buy._premarket_buy_monitor_loop()
    adapter.get_order_fill.assert_called_once_with("old")
    if terminal:
        remove.assert_called_once_with("old", None)
    else:
        remove.assert_not_called()
    retry.assert_not_called()
