"""E 收盘信号、组合、竞价与延迟开仓在同一持仓快照上的一致性。全程离线。"""
import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pandas as pd
import pytest

from scripts import run_paper_ab_filtered_daily_ops as ops, run_strategy_e_signal as signal
from src.combined_live_engine import CombinedLiveEngine
from src.daemon import buy, jobs
from src.portfolio_ace_m import FRAMEWORK_ACE_M_L, GATE_FULL, GATE_REDUCED
from src.rolling_signal_store import ERROR, NO_SIGNAL_OCCUPIED, SIGNAL_READY, save_recent_signal, signal_run_by_signal_date


DAY = "20261214"
ACTION = "20261215"
CODE = "300001.SZ"


def holding(leg, code="000001.SZ", status="open"):
    return dict(strategy_leg=leg, ts_code=code, status=status, buy_date=DAY, planned_exit_date=ACTION, shares=100)


@pytest.fixture
def flow(tmp_path, monkeypatch):
    root = tmp_path
    out = root / "reports" / "strategy_e"
    plan = root / "plans"
    plan.mkdir()
    pos = root / "data" / "processed" / "positions.json"
    pos.parent.mkdir(parents=True)
    cfg = root / "config" / "config.json"
    cfg.parent.mkdir()
    spec = Path("config/strategy_e_r1_scenarios.json")
    (root / spec).write_bytes((signal.PROJECT_ROOT / spec).read_bytes())
    candidate = dict(
        ts_code=CODE, name="测试标的", exit_rule="fixed_t2_close", turnover_rate=1.5, fd_amount_to_circ_mv=.002,
        amount_ratio_1d=2.5, _e_final_score=.8, limit_close=10., fill_probability=1., allow_buy_reliable=True,
    )
    pool = pd.DataFrame([candidate, dict(candidate, ts_code="300002.SZ")])
    for name, value in {
        "PROJECT_ROOT": root, "OUTPUT_DIR": out, "DAILY_OPS_DIR": plan, "POSITIONS_PATH": pos,
        "ROLLING_SIGNAL_PATH": out / "e_signals_recent.json", "RUN_STATUS_PATH": out / "e_signal_runs_recent.json",
        "compute_segment_retreat_states": lambda _: {}, "load_e_candidates": lambda _: pool.copy(),
    }.items():
        monkeypatch.setattr(signal, name, value)
    monkeypatch.setattr(ops, "PROJECT_ROOT", root)
    engine = CombinedLiveEngine.__new__(CombinedLiveEngine)
    engine.project_root, engine.positions_path = root, pos
    engine.load_latest_abc_orders = lambda: (None, pd.DataFrame())
    engine.compute_e_preview = lambda _: {}
    engine.equity_curve_stop_check = lambda _: SimpleNamespace(allowed=True, halt_valid=True, reason="正常", source="test")

    def generate(rows, framework=FRAMEWORK_ACE_M_L):
        engine.config = {"portfolio_framework": framework}
        cfg.write_text(json.dumps(engine.config))
        pos.write_text(json.dumps(rows))
        signal.run_signal_generation(DAY, dry_run=False)
        return signal_run_by_signal_date(signal.RUN_STATUS_PATH, DAY)

    return SimpleNamespace(generate=generate, engine=engine, pos=pos, plan=plan, root=root)


@pytest.mark.parametrize("leg", ["M", "L", "ML"])
@pytest.mark.parametrize("status", ["open", "sell_pending", "closed"])
def test_parallel_position_preserves_e_priority_and_planned_exit(flow, leg, status, capsys):
    run = flow.generate([holding(family, f"00000{i}.SZ", status) for i, family in enumerate(leg, 1)])
    assert run["status"] == SIGNAL_READY
    assert run["candidate_count"] == 2 and run["ts_code"] == CODE
    ops._print_e_status(DAY, pd.DataFrame())
    assert "E 可能触发" in capsys.readouterr().out
    _, decisions, orders = flow.engine.build_mode1_plan(ACTION)
    assert "ALLOW_E_BUY" in decisions.action.tolist()
    assert orders.strategy_leg.tolist() == ["E"] and orders.ts_code.tolist() == [CODE]
    assert orders.iloc[0].exit_n_days == 1


@pytest.mark.parametrize("leg", ["A", "C", "E", "E2", "B", "未知", ""])
def test_old_ace_and_unknown_positions_stay_blocking_even_on_exit_day(flow, leg, capsys):
    run = flow.generate([holding("L"), holding(leg, status="sell_pending")])
    assert run["status"] == NO_SIGNAL_OCCUPIED and run["candidate_count"] == 2
    assert run["counterfactual_e_status"] == "CANDIDATE_AVAILABLE"
    assert flow.engine.load_yesterday_e_signal(ACTION) is None
    ops._print_e_status(DAY, pd.DataFrame())
    assert "E 可能触发" not in capsys.readouterr().out


@pytest.mark.parametrize("framework", ["ace_m", "unknown", ""])
def test_only_explicit_new_framework_allows_parallel_holdings(flow, framework):
    run = flow.generate([holding("L")], framework)
    assert run["status"] == NO_SIGNAL_OCCUPIED
    assert flow.engine.build_mode1_plan(ACTION)[2].empty


@pytest.mark.parametrize("leg", ["A", "C"])
def test_planned_ac_remains_first_with_old_l(flow, leg):
    ac = pd.DataFrame([dict(strategy_leg=leg, side="BUY", ts_code="000003.SZ", planned_order_date=ACTION,
                            round_lot_shares=100, reference_price=10.)])
    ac.to_csv(flow.plan / f"{DAY}_planned_orders.csv", index=False)
    run = flow.generate([holding("L")])
    assert run["status"] == NO_SIGNAL_OCCUPIED and run["candidate_count"] == 2
    flow.engine.load_latest_abc_orders = lambda: (None, ac)
    assert flow.engine.build_mode1_plan(ACTION)[2].strategy_leg.tolist() == [leg]


@pytest.mark.parametrize("row", [holding("L", "300001"), holding("M", "300001.sz"),
                                 holding("L", ""), holding("M", status="unknown")])
def test_recheck_after_snapshot_change_and_same_day_rerun_revokes_formal_signal(flow, row):
    assert flow.generate([])["status"] == SIGNAL_READY
    signed = flow.engine.load_yesterday_e_signal(ACTION)
    flow.pos.write_text(json.dumps([row]))
    _, decisions, orders = flow.engine.build_mode1_plan(ACTION)
    assert orders.empty and "BLOCK_E_BUY" in set(decisions.action)
    run = flow.generate([row])
    assert run["status"] == NO_SIGNAL_OCCUPIED and run["candidate_ts_code"] == CODE
    assert run["candidate_count"] == 2
    save_recent_signal(flow.root / "reports/strategy_e2/e2_signals_recent.json", signed, strategy_leg="E")
    assert flow.engine.load_yesterday_e_signal(ACTION) is None
    assert flow.engine.load_today_e_signal(DAY) is None


@pytest.mark.parametrize("invalid", ["{", "{}", "[null]"])
def test_broken_position_ledger_never_behaves_like_empty_account(flow, invalid, capsys):
    assert flow.generate([])["status"] == SIGNAL_READY
    flow.pos.write_text(invalid)
    signal.run_signal_generation(DAY, dry_run=False)
    assert signal_run_by_signal_date(signal.RUN_STATUS_PATH, DAY)["status"] == ERROR
    assert flow.engine.load_yesterday_e_signal(ACTION) is None
    with pytest.raises(ValueError):
        flow.engine.build_mode1_plan(ACTION)
    ops._print_e_status(DAY, pd.DataFrame())
    assert "禁止开仓" in capsys.readouterr().out


@pytest.mark.parametrize("mode, mult, available, expected", [
    (GATE_FULL, 1., 35_000, 34_500), (GATE_REDUCED, 1., 35_000, 20_000),
    (GATE_FULL, .3, 35_000, 24_750), (GATE_FULL, 1., 5_000, 0.),
])
def test_parallel_positions_consume_budget_before_e_sizing(flow, monkeypatch, mode, mult, available, expected):
    flow.generate([holding("L")])
    orders = flow.engine.build_mode1_plan(ACTION)[2]
    account = SimpleNamespace(total_asset=100_000, available_cash=available)
    cfg = dict(flow.engine.config, live_trade={"cash_buffer_amount": 500})
    for name, value in {
        "load_json_config": lambda _: cfg, "load_positions": flow.engine.load_positions,
        "_ace_gate_mode_for": lambda _: mode, "loss_streak_multiplier_for": lambda *_: mult,
        "_signal_day_amount": lambda *_: 1e9, "_notify": Mock(),
    }.items():
        monkeypatch.setattr(buy, name, value)
    sized = buy.resize_buy_orders_for_live_account(
        orders, account, {}, 0, log_adjust=False, m_market_value=65_000, action_date=ACTION,
    ).iloc[0]
    assert sized.live_target_amount == pytest.approx(expected)
    if not expected:
        assert sized.round_lot_shares == 0 and "ENTRY_MIN_80_PCT_UNREACHABLE" in sized.risk_flags
    assert sized.live_hard_cap_amount <= min(available - 500, 34_500) + 1e-6


@pytest.mark.parametrize("snapshot", ["local", "broker"])
def test_auction_and_retry_reject_same_code_in_changed_positions(monkeypatch, snapshot):
    cfg = {"portfolio_framework": FRAMEWORK_ACE_M_L}
    old = "300001" if snapshot == "local" else "000001"
    adapter = Mock()
    adapter.query_account.return_value = SimpleNamespace(total_asset=100_000, available_cash=35_000)
    adapter.query_positions.return_value = [SimpleNamespace(ts_code="300001", volume=100)] if snapshot == "broker" else []
    auction = Mock()
    for name, value in {
        "_qmt_get": lambda _: adapter, "load_positions": lambda: [holding("L", old)],
        "now_beijing": lambda: dt.datetime(2026, 12, 15, 9, 24), "load_json_config": lambda _: cfg,
        "logger": Mock(return_value=Mock()), "_broker_has_preexisting_strategy_position": lambda _: False,
        "_e_auction_buy_one": auction, "_notify": Mock(),
    }.items():
        monkeypatch.setattr(buy, name, value)
    buy._e_auction_buy_worker([{"ts_code": CODE}], {}, ACTION)
    auction.assert_not_called()
    with patch("src.live_order_gateway.LiveOrderGateway", autospec=True):
        assert not buy._e_place_order_direct(CODE, "测试标的", 100, DAY, "E", 1, cfg, {}, "")
    adapter.place_order.assert_not_called()


@pytest.mark.parametrize("framework, unresolved, expected", [
    (FRAMEWORK_ACE_M_L, False, 1), (FRAMEWORK_ACE_M_L, True, 0), ("ace_m", False, 0),
])
def test_startup_e_recovery_waits_for_pending_orders_then_checks_ace(monkeypatch, framework, unresolved, expected):
    retry = Mock()
    decisions = pd.DataFrame([{"strategy_leg": "E", "action": "ALLOW_E_BUY", "ts_code": CODE}])
    pending = Mock(side_effect=[[{}], [{}] if unresolved else []])
    for name, value in {
        "now_beijing": lambda: dt.datetime(2026, 12, 15, 10), "is_trade_day": lambda _: True,
        "load_pending_buys": pending, "job_opening_buy": Mock(), "framework_from_config": lambda: framework,
        "_pov_active_today": lambda: False, "_e_retry_running": lambda: False,
        "has_position_bought_today": lambda _: False, "has_open_local_position": lambda family: family != "ACE",
        "read_cached_combined_decisions": lambda: (decisions, None), "_start_e_retry_thread": retry,
        "logger": Mock(return_value=Mock()),
    }.items():
        monkeypatch.setattr(jobs, name, value)
    jobs.startup_catchup_opening_buy()
    assert retry.call_count == expected
