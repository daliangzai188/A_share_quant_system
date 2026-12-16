"""C/L 动态六四分仓。临时正式计划 + 模拟券商，贯通定仓、竞价、竞价后恢复和开盘补仓。"""
from __future__ import annotations

from unittest.mock import patch

import pytest

from src.daemon import buy, buy_l, jobs, state
from src.portfolio_ace_m import CL_REFERENCE_VERSION
from tests.test_al_split_execution import A as C, ASSET, DAY, L, M, PREV, session


@pytest.fixture(autouse=True)
def _verified_c(session, monkeypatch):
    original = session.plan

    def plan(**changes):
        original(**changes)
        if changes.get("leg") == "C":
            session.confirm_normal_c(monkeypatch)

    monkeypatch.setattr(session, "plan", plan)


def _reference(preference):
    def rows(leg):
        loss = -.01 if leg == preference or preference == "" else -.10
        return [dict(action_date="202609" + entry, exit_date="202609" + exit_day, ret=ret)
                for entry, exit_day, ret in [("01", "03", loss), ("07", "09", .03), ("15", "18", -.02)]]

    return dict(version=CL_REFERENCE_VERSION, signal_date=PREV, planned_buy_date=DAY, preference=preference,
                C_count=9, C=rows("C"), L_count=18, L=rows("L"))


def _recover(session):
    return buy._enqueue_opening_pov_from_plan(
        session.orders_path, open_action="ALLOW_ABC_BUY_PREVIEW", reason="模拟重启恢复")


@pytest.mark.parametrize("preference,c_pct,l_pct", [("C", .597, .398), ("L", .398, .597)])
@pytest.mark.parametrize("mult", [1., .3])
def test_cl_auction_pov_and_opening_use_same_target(session, preference, c_pct, l_pct, mult):
    session.plan(leg="C")
    session.signal(cl_reference=_reference(preference))
    session.streak = mult
    row = session.resize()
    assert row.live_cl_preference == preference and not row.live_al_joint
    assert row.live_joint_l_code == L
    assert row.live_target_amount == pytest.approx(ASSET * c_pct * mult)
    assert session.opening_budget()["amount"] == pytest.approx(ASSET * l_pct * mult)
    jobs.job_premarket_buy()
    [pending] = state.load_pending_buys()
    [pov] = state._pov_load_state()["items"]
    assert pending["entry_target_amount"] == pytest.approx(row.live_target_amount)
    assert pending["entry_min_acceptable_amount"] == pytest.approx(row.live_target_amount * .8 / .825)
    assert pending["al_allocation"] == pov["al_allocation"]
    assert pov["al_allocation"]["cl_preference"] == preference
    assert pov["target_actual_amount"] == pytest.approx(row.live_target_amount)
    assert pov["hard_cap_amount"] == pytest.approx(pending["entry_hard_cap_amount"])
    buy_l.job_l_premarket_buy()
    c_order, l_order = session.adapter.orders
    assert (c_order.strategy_leg, l_order.strategy_leg) == ("C", "L")
    [item] = state._l_load_state()["items"]
    assert (item["cl_ace_code"], item["cl_preference"], item["al_ace_code"]) == (C, preference, "")
    assert item["target_amount"] == pytest.approx(ASSET * l_pct * mult)
    assert item["target_amount"] + pov["hard_cap_amount"] <= ASSET * .995 + .01
    assert c_order.quantity * c_order.price <= pov["hard_cap_amount"] + .01
    assert l_order.quantity * l_order.price <= item["target_amount"] + .01
    assert (c_order.quantity * c_order.price + l_order.quantity * l_order.price) <= ASSET - 1_000 + .01


@pytest.mark.parametrize("damage", ["missing", "stale", "future", "bad_score", "truncated"])
def test_unverified_reference_blocks_both_auctions_and_pov(session, damage):
    session.plan(leg="C")
    ref = _reference("L")
    if damage == "missing":
        ref = None
    elif damage == "stale":
        ref["signal_date"] = "20260917"
    elif damage == "future":
        ref["L"][-1]["exit_date"] = DAY
    elif damage == "bad_score":
        ref["preference"] = "C"
    else:
        ref["C"].pop()
    session.signal(cl_reference=ref)
    with pytest.raises(ValueError, match="C/L"):
        session.resize()
    with pytest.raises(ValueError, match="C/L"):
        session.opening_budget()
    jobs.job_premarket_buy()
    buy_l.job_l_premarket_buy()
    assert not _recover(session)
    assert not session.adapter.orders and not state.load_pending_buys()
    assert not state._pov_load_state().get("items") and not state._l_load_state().get("items")
    item = dict(stage="select", signal=buy_l._l_signal_for_today(DAY))
    buy_l._l_pov_round({"date": DAY, "items": [item]}, {}, session.config, DAY)
    assert item["done"] and "分仓校验失败" in item["done_reason"]
    assert not session.adapter.orders


@pytest.mark.parametrize("mode,allowed,c_pct,l_pct", [
    ("FULL", False, .825, .17), ("REDUCED", True, .20, .60), ("REDUCED", False, .20, .25),
])
def test_stopped_legs_do_not_require_reference(session, mode, allowed, c_pct, l_pct):
    session.plan(leg="C")
    session.mode = mode
    session.signal(l_allowed=allowed)
    assert session.resize().live_target_amount == pytest.approx(ASSET * c_pct)
    assert session.opening_budget()["amount"] == pytest.approx(ASSET * l_pct)


def test_tied_history_preserves_original_c_and_l(session):
    session.plan(leg="C")
    session.signal(cl_reference=_reference(""))
    assert session.resize().live_target_amount == pytest.approx(165_000)
    assert session.opening_budget()["amount"] == pytest.approx(34_000)
    jobs.job_premarket_buy()
    buy_l.job_l_premarket_buy()
    [item] = state._l_load_state()["items"]
    assert item["target_amount"] == pytest.approx(34_000)


@pytest.mark.parametrize("block", ["prior_m", "prior_l", "same_stock", "st_l", "old_c_signal", "disabled"])
def test_ineligible_cl_never_uses_dynamic_weights(session, block):
    session.plan(leg="C", signal_date="20260917" if block == "old_c_signal" else PREV)
    if block == "prior_m":
        session.hold("M", M, 20_000, PREV)
    elif block == "prior_l":
        session.hold("L", L, 20_000, PREV)
    elif block == "same_stock":
        session.signal(ts_code=C)
    elif block == "st_l":
        session.signal(name="*ST模拟")
    elif block == "disabled":
        session.config["strategy_l"] = {"enabled": False}
    row = session.resize()
    assert not row.live_cl_preference and not row.live_al_joint
    assert row.live_target_amount == pytest.approx(165_000)
    if block not in ("prior_m", "old_c_signal", "st_l"):
        buy_l.job_l_premarket_buy()
        assert not session.adapter.orders


@pytest.mark.parametrize("surviving_state", ["pending", "pov"])
def test_c_first_late_change_does_not_reverse_allocation(session, surviving_state):
    session.plan(leg="C")
    session.signal(cl_reference=_reference("L"))
    jobs.job_premarket_buy()
    if surviving_state == "pending":
        state._pov_save_state({"date": DAY, "items": []})
    else:
        state.clear_pending_buys()
    session.signal(cl_reference=_reference("C"))
    assert session.resize().live_target_amount == pytest.approx(79_600)
    assert session.opening_budget()["amount"] == pytest.approx(119_400)
    session.signal_path.unlink()
    assert session.resize().live_target_amount == pytest.approx(79_600)


@pytest.mark.parametrize("stage", ["pov", "select"])
def test_l_first_c_recovery_respects_committed_target(session, stage):
    session.plan(leg="C")
    session.signal(cl_reference=_reference("C"))
    buy_l.job_l_premarket_buy()
    saved = state._l_load_state()
    [item] = saved["items"]
    item["stage"] = stage
    if stage == "pov":
        session.hold("L", L, 35_000, DAY)
        item.update(auction_filled_qty=3500, auction_cost=35_000)
    state._l_save_state(saved)
    session.signal_path.unlink()
    assert _recover(session)
    [pov] = state._pov_load_state()["items"]
    assert pov["target_actual_amount"] == pytest.approx(119_400)
    assert pov["hard_cap_amount"] + item["target_amount"] <= ASSET * .995 + .01


def test_todays_c_partial_fill_is_reserved_only_once(session):
    session.plan(leg="C")
    session.signal(cl_reference=_reference("C"))
    session.hold("C", C, 50_000, DAY)
    assert session.opening_budget()["amount"] == pytest.approx(79_600)


@pytest.mark.parametrize("c_submitted", [False, True])
def test_l_zero_fill_keeps_preference_in_first_pov_round(session, c_submitted):
    session.plan(leg="C")
    session.signal(cl_reference=_reference("C"))
    if c_submitted:
        jobs.job_premarket_buy()
    buy_l.job_l_premarket_buy()
    saved = state._l_load_state()
    [item] = saved["items"]
    item.update(stage="select", auction_filled_qty=0)
    session.signal(cl_reference=_reference("L"))
    session.adapter.quotes[L].open_price = 10.0
    session.adapter.quotes[L].last_price = 10.5
    with patch.object(buy_l, "buy_quote_stale_skip", return_value=None):
        buy_l._l_pov_round(saved, {}, session.config, DAY)
    assert item["stage"] == "pov" and item["cl_preference"] == "C"
    assert item["target_amount"] == pytest.approx(79_600)
    assert len(session.adapter.orders) == 1 + int(c_submitted)  # 高于开盘 +2%，不能挂单。


def test_c_lock_cannot_be_reused_by_an_older_c_plan(session):
    session.plan(leg="C")
    session.signal(cl_reference=_reference("C"))
    jobs.job_premarket_buy()
    session.plan(leg="C", signal_date="20260917")
    with pytest.raises(ValueError, match="信号日"):
        session.resize()


def test_legacy_a_lock_survives_plan_refresh(session):
    session.plan(leg="A")
    legacy = dict(day=DAY, a_code=C, l_code=L, allowed=True, target=79_600, hard=79_600)
    state._pov_save_state({"date": DAY, "items": [dict(al_allocation=legacy)]})
    session.signal_path.unlink()
    row = session.resize()
    assert row.live_al_joint and not row.live_cl_preference
    assert row.live_target_amount == pytest.approx(legacy["target"])
