"""C 公告风险凭据、竞价、重启、补仓和同票限制。所有券商操作只走内存桩。"""
from __future__ import annotations

import json
from unittest.mock import Mock, patch

import pytest

from src import c_risk
from src.daemon import buy, buy_l, buy_m, jobs, plans, state
from src.portfolio_ace_m import C_RISK_LIMIT_PCT, ace_limits
from tests.test_al_split_execution import A as C, ASSET, DAY, L, M, PREV, session
from tests.test_cl_execution import _recover, _reference
from tests.test_ml_execution import market, m_item, AUCTION, RESULT


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(c_risk, "_bj_stamp", lambda: DAY + "092000")
    monkeypatch.setattr(c_risk, "get_project_root", lambda: tmp_path)

    def write(decision, code=C, **updates):
        row = dict(strategy_leg="C", signal_date=PREV, ts_code=code, planned_order_date=DAY)
        c_risk.save_request(tmp_path, row, PREV, {"c_risk_enabled": True})
        req = c_risk.request_for(row, DAY)
        ref = tmp_path / c_risk.REFERENCE_PATH
        ref.parent.mkdir(parents=True, exist_ok=True)
        if decision is not None:
            result = dict(req, stage="PREOPEN", observed=DAY+"083300", decision=decision, reason="模拟核对")
            result.update(updates)
            ref.write_text(json.dumps(dict(signal_date=PREV, c_risk=result)), encoding="utf-8")
        elif ref.exists():
            ref.unlink()
    return write


def _c_plan(session):
    session.config["c_risk_enabled"] = True
    session.plan(leg="C")
    session.signal(cl_reference=_reference("C"))


@pytest.mark.parametrize("mode,streak", [("FULL", 1.), ("FULL", .3), ("REDUCED", 1.), ("REDUCED", .3)])
@pytest.mark.parametrize("preference", ["C", "L", ""])
def test_limit_only_tightens_after_joint_and_streak(mode, streak, preference):
    original = ace_limits(mode, ASSET, 0, streak_mult=streak, l_self_allowed=True, cl_preference=preference)
    limited = ace_limits(mode, ASSET, 0, streak_mult=streak, l_self_allowed=True,
                         cl_preference=preference, c_risk_limited=True)
    assert C_RISK_LIMIT_PCT == .10
    assert limited["uncapped_target_amount"] == pytest.approx(original["target_amount"])
    assert limited["target_pct"] == pytest.approx(min(original["target_pct"], .10))
    assert limited["hard_pct"] == pytest.approx(min(original["hard_pct"], .10))
    assert limited["min_amount"] == pytest.approx(limited["target_amount"] * .8 / .825)


@pytest.mark.parametrize("decision", ["BLOCK", "BAD", None])
def test_invalid_proof_never_places_c_or_rebuilds_a_pov(session, evidence, decision):
    _c_plan(session)
    evidence(decision)
    with pytest.raises(plans.AllocationError):
        session.resize()
    jobs.job_premarket_buy()
    assert not state.load_pending_buys()
    assert not _recover(session)
    assert not session.adapter.orders


def test_c_proof_bound_to_date_and_stock_does_not_block_a(session, evidence):
    _c_plan(session)
    evidence("NORMAL", code=L)
    with pytest.raises(plans.AllocationError):
        session.resize()
    evidence("NORMAL", signal_date="20260917")
    with pytest.raises(plans.AllocationError):
        session.resize()
    evidence("BLOCK")
    session.plan(leg="A")
    assert session.resize().live_target_amount == pytest.approx(ASSET * .398)


@pytest.mark.parametrize("mode,streak,pref,c_pct,hard,l_pct", [
    ("FULL", 1., "C", .10, .10, .398),
    ("FULL", .3, "L", .10, .10, .597 * .3),
    ("FULL", 1., "", .10, .10, .17),
    ("REDUCED", .3, "C", .06, .085, .18),
])
def test_limit_from_first_order_no_redistribution_to_l(session, evidence, mode, streak, pref, c_pct, hard, l_pct):
    _c_plan(session)
    session.mode, session.streak = mode, streak
    session.signal(cl_reference=_reference(pref))
    evidence("NORMAL")
    original = session.resize().live_target_amount
    evidence("LIMIT")
    jobs.job_premarket_buy()
    [pending] = state.load_pending_buys()
    [item] = state._pov_load_state()["items"]
    locked = pending["al_allocation"]
    assert locked == item["al_allocation"]
    assert locked["c_risk"] == "LIMIT" and locked["c_reserved"] == pytest.approx(original)
    assert locked["target"] == pytest.approx(ASSET * c_pct)
    assert locked["hard"] == pytest.approx(ASSET * hard)
    assert item["target_actual_amount"] == pytest.approx(ASSET * c_pct)
    assert item["min_acceptable_amount"] == pytest.approx(ASSET * c_pct * .8 / .825)
    assert item["hard_cap_amount"] == pytest.approx(ASSET * hard)
    [order] = session.adapter.orders
    assert 0 < order.price * order.quantity <= ASSET * hard + 1e-6
    assert session.opening_budget()["amount"] == pytest.approx(ASSET * l_pct)
    buy_l.job_l_premarket_buy()
    [l_item] = state._l_load_state()["items"]
    assert l_item["target_amount"] == pytest.approx(ASSET * l_pct)
    evidence("NORMAL")
    assert session.resize().live_hard_cap_amount <= ASSET * hard + 1e-6


def _slice(session, item):
    quote = session.adapter.quotes[C]
    quote.open_price = quote.last_price = 10.
    quote.amount, quote.ask_prices = 5e7, [10.]
    with patch.object(buy, "_has_pending_buy_for_code", return_value=False), \
         patch.object(buy, "_pov_submit_buy_slice", return_value=(False, None)) as submit, \
         patch.object(buy, "_pov_log_slice"), patch.object(buy, "buy_quote_stale_skip", return_value=None):
        buy._pov_execute_slice(item, {}, .10, .18, .02, DAY, Mock(), config=session.config)
        return submit


def test_late_plan_rebuild_uses_original_limit_and_partial_cost(session, evidence):
    _c_plan(session)
    evidence("LIMIT")
    assert _recover(session)
    [item] = state._pov_load_state()["items"]
    assert item["target_actual_amount"] == ASSET * .1
    session.hold("C", C, 7_000, DAY)
    session.broker[0].cost_price = 10.
    session.adapter.account["total_asset"] = 180_000.
    evidence("NORMAL")
    submit = _slice(session, item)
    submit.assert_called_once()
    args = submit.call_args.args
    assert args[5] == 7_000.
    assert 0 < args[7] * args[11] <= 18_000 - args[5]
    session.broker[0].cost_price = 0.
    _slice(session, dict(item, slice_no=0)).assert_not_called()


@pytest.mark.parametrize("problem", ["missing", "block", "cap", "snapshot", "stale", "asset"])
def test_retry_and_pov_revalidate_before_ordering(session, evidence, problem):
    _c_plan(session)
    evidence("LIMIT")
    jobs.job_premarket_buy()
    [pending] = state.load_pending_buys()
    [item] = state._pov_load_state()["items"]
    if problem == "missing":
        evidence(None)
    elif problem == "block":
        evidence("BLOCK")
    elif problem == "cap":
        pending["entry_hard_cap_amount"] = item["hard_cap_amount"] = ASSET * .85
    elif problem == "snapshot":
        pending["entry_equity_snapshot"] = item["equity_snapshot"] = 0.
    elif problem == "stale":
        pending["al_allocation"]["day"] = item["al_allocation"]["day"] = PREV
    else:
        session.adapter.account["total_asset"] = 0.
    assert buy._resubmit_premarket_buy(pending, {}, session.config) is None
    _slice(session, item).assert_not_called()
    assert len(session.adapter.orders) == 1


def test_retry_cash_and_smaller_asset_limit(session, evidence):
    _c_plan(session)
    evidence("LIMIT")
    jobs.job_premarket_buy()
    [pending] = state.load_pending_buys()
    session.adapter.account["total_asset"] = 140_000.
    new = buy._resubmit_premarket_buy(pending, {}, session.config)
    assert new and 0 < new["qty"] * new["ref_price"] <= 14_000
    session.hold("C", C, 7_000, DAY)
    session.broker[0].cost_price = 10.
    assert buy._resubmit_premarket_buy(new, {}, session.config) is None


@pytest.mark.parametrize("decision", ["BLOCK", None])
def test_cancelled_c_same_stock_avoided_by_l_and_m(market, evidence, decision):
    case, adapter = market
    case.config["c_risk_enabled"] = True
    evidence(decision, code=L)
    assert not plans._blocked_c_aliases(PREV, case.config)
    assert L in plans._blocked_c_aliases(DAY, case.config)
    case._premarket(adapter)
    assert not adapter.orders
    case._run(buy_m.job_m_premarket_buy, adapter, now=AUCTION)
    assert [order.ts_code for order in adapter.orders] == [M]
    assert not m_item(case).get("ml_l_code")
    assert m_item(case)["target_amount"] == pytest.approx(82_500.)
    case._run(buy_l.job_l_after_auction, adapter, now=RESULT)
    assert not case.l_state.exists()


@pytest.mark.parametrize("run", [buy_l._l_pov_round, buy_m._m_pov_round])
def test_recovered_l_and_m_stop_supplementing_same_stock(evidence, run):
    evidence("BLOCK", code=M)
    item = dict(stage="pov", ts_code=M)
    run({"items": [item]}, {}, {"c_risk_enabled": True}, DAY)
    assert item["done"] and "C 风险" in item["done_reason"]


@pytest.mark.parametrize("decision", ["BLOCK", None, "NORMAL", "LIMIT"])
@pytest.mark.parametrize("reduced", [True, False])
def test_production_daily_columns_and_combined_plan(session, tmp_path, evidence, decision, reduced):
    """实际计划列经过 CSV 读回和组合状态机，验证 C 阻断后不会误读昨日 E。"""
    from types import SimpleNamespace

    import pandas as pd

    from scripts import run_paper_ab_filtered_daily_ops as daily
    from tests import test_strategy_c_profile_exit as profiles
    from tests.test_equity_curve_stop import make_engine

    _c_plan(session)
    evidence(decision)
    selected = profiles.StrategyCProfileExitTests.selected(profiles.THIRD_PROFILE)
    selected["ts_code"], selected["name"] = C, "模拟测试"
    cfg = json.loads(profiles.CONFIG_PATH.read_text(encoding="utf-8"))
    with patch.object(daily, "next_trade_day", side_effect=[DAY, "20260922"]):
        order = daily.estimate_planned_order(cfg, selected, PREV, live_plan_mode=True, runtime_config=session.config)
    c_risk.save_request(tmp_path, order, PREV, session.config)
    request = json.loads((tmp_path / c_risk.REQUEST).read_text(encoding="utf-8"))
    assert (request["signal_date"], request["planned_buy_date"], request["code"]) == (PREV, DAY, C)
    order.to_csv(session.orders_path, index=False)
    engine = make_engine(allowed=True)
    engine.project_root = tmp_path
    engine.config.update(session.config)
    engine.load_latest_abc_orders = lambda: (session.orders_path, pd.read_csv(session.orders_path))
    engine.load_yesterday_e_signal = Mock(side_effect=AssertionError("C 入选时不得改买 E"))
    if reduced:
        session.mode = "REDUCED"
        engine.equity_curve_stop_check = lambda _: SimpleNamespace(allowed=False, halt_valid=True, source="模拟")
    _, decisions, planned = engine.build_mode1_plan(DAY)
    engine.load_yesterday_e_signal.assert_not_called()
    assert "c_risk" not in planned.columns
    if decision in ("BLOCK", None):
        assert planned.empty
        assert {"BLOCK_ABC_BUY", "BLOCK_E_BUY", "BLOCK_E"}.issubset(set(decisions.action))
        assert "ALLOW_E_SIGNAL" not in set(decisions.action)
    else:
        assert len(planned) == 1 and planned.iloc[0].strategy_leg == "C"
        if decision == "LIMIT":
            assert "10%" in "".join(decisions.reason)
            if reduced:
                assert "20.0%" not in "".join(decisions.reason)
        planned.to_csv(session.orders_path, index=False)
        session.decisions = decisions
        row = session.resize()
        expected_pct = .1 if decision == "LIMIT" else (.20 if reduced else .597)
        assert row.live_target_amount == pytest.approx(ASSET * expected_pct)



def test_disabled_l_cannot_increase_limited_c_on_restart(session, evidence):
    _c_plan(session)
    session.config["strategy_l"] = {"enabled": False}
    evidence("LIMIT")
    jobs.job_premarket_buy()
    [item] = state._pov_load_state()["items"]
    assert item["target_actual_amount"] == pytest.approx(ASSET * .10)
    evidence("NORMAL")
    assert session.resize().live_target_amount == pytest.approx(ASSET * .10)


@pytest.mark.parametrize("damage", ["missing", "broken", "mismatch"])
def test_blocked_decision_still_excludes_same_l_m_when_request_is_lost(market, evidence, tmp_path, damage):
    import pandas as pd
    from tests.daemon_testing import patch_daemon

    case, adapter = market
    case.config["c_risk_enabled"] = True
    if damage == "broken":
        evidence("NORMAL", code=L)
        (tmp_path / c_risk.REQUEST).write_text("{", encoding="utf-8")
    elif damage == "mismatch":
        evidence("BLOCK", code=C)
    decisions = pd.DataFrame([dict(action="BLOCK_ABC_BUY", strategy_leg="C", ts_code=L.split(".")[0])])
    with patch_daemon("POV_STATE_FILE", tmp_path / "pov.json"):
        case._premarket(adapter, decisions=decisions)
        assert not adapter.orders
        case._run(buy_m.job_m_premarket_buy, adapter, now=AUCTION, decisions=decisions)
        assert [order.ts_code for order in adapter.orders] == [M]
        assert m_item(case)["target_amount"] == pytest.approx(82_500.)
        blocked = case._run(lambda: plans._blocked_c_aliases(DAY, case.config), adapter, now=AUCTION, decisions=decisions)
        assert L.split(".")[0] in blocked
        if damage == "mismatch":
            assert C in blocked


@pytest.mark.parametrize("remaining", ["auction", "pov", "finished"])
def test_c_lock_outlives_risk_revocation_until_settled(session, evidence, remaining):
    import pandas as pd

    _c_plan(session)
    evidence("LIMIT")
    jobs.job_premarket_buy()
    evidence("BLOCK")
    session.decisions = pd.DataFrame([dict(action="BLOCK_ABC_BUY", strategy_leg="C", ts_code=C)])
    if remaining != "auction":
        state.clear_pending_buys()
    pov = state._pov_load_state()
    pov["items"][0]["done"] = remaining != "pov"
    state._pov_save_state(pov)
    ctx = buy_m._m_ace_context(DAY, [], ASSET, config=session.config)
    assert not ctx["plan_active"]
    assert ctx["active"] == (remaining != "finished")
    assert not buy_m._active_c_commitment(PREV, session.config)
    if remaining != "finished":
        item = dict(ts_code=M, stage="pov", signal={"signal_date": PREV})
        buy_m._m_pov_round({"items": [item]}, {}, session.config, DAY)
        assert item["done"] and "C 仍有" in item["done_reason"]


def test_risk_check_never_removes_existing_sell_plan_or_a_priority(tmp_path, evidence):
    import pandas as pd
    from tests.test_equity_curve_stop import make_engine

    evidence("BLOCK")
    holding = dict(strategy_leg="E", ts_code=M, status="open", buy_date=PREV, planned_exit_date=DAY,
                   shares=100, name="到期卖出", buy_price=12., signal_date="20260917")
    engine = make_engine(allowed=True, positions=[holding])
    engine.project_root = tmp_path
    engine.config["c_risk_enabled"] = True
    c_row = dict(strategy_leg="C", ts_code=C, signal_date=PREV, side="BUY", planned_order_date=DAY,
                 reference_price=10., round_lot_shares=100)
    engine.load_latest_abc_orders = lambda: (None, pd.DataFrame([c_row]))
    _, _, orders = engine.build_mode1_plan(DAY)
    assert list(zip(orders.strategy_leg, orders.ts_code, orders.side)) == [("E", M, "SELL")]
    engine.load_positions = lambda: []
    engine.load_latest_abc_orders = lambda: (None, pd.DataFrame([c_row, dict(c_row, strategy_leg="A", ts_code=L)]))
    _, _, orders = engine.build_mode1_plan(DAY)
    assert list(zip(orders.strategy_leg, orders.ts_code, orders.side)) == [("A", L, "BUY")]
    engine.load_latest_abc_orders = lambda: (None, pd.DataFrame([c_row, dict(c_row, ts_code=M)]))
    _, decisions, orders = engine.build_mode1_plan(DAY)
    assert orders.empty and set(decisions.loc[decisions.action == "BLOCK_ABC_BUY", "ts_code"]) == {C, M}
