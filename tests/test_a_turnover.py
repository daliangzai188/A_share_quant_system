"""A 缩量只缩小本次额度。计划、预挂、重启和补仓共用真实函数和内存券商。"""
from __future__ import annotations

import json
from unittest.mock import Mock

import pandas as pd
import pytest

from src import a_turnover
from src.ace_m_replay import replay_ace_m_l
from src.daemon import buy, buy_l, jobs, plans, state
from src.limit_source_quality import _records
from tests.daemon_testing import patch_daemon
from tests.test_al_split_execution import A, ASSET, DAY, L, PREV, session
from tests.test_al_split_replay import D1, D2, DAYS, _plan
from tests.test_c_risk_execution import _slice
from tests.test_cl_execution import _recover


def _days(root, same=20, other=0, own=60):
    days = [d.strftime("%Y%m%d") for d in pd.bdate_range(end=DAY, periods=21)]
    daily = root / "daily"
    daily.mkdir()
    for i, d in enumerate(days[:-1]):
        rows = []
        for j in range(same + other + 1):
            code = A if j == 0 else ("%06d.SZ" % (300000+j) if j <= same else "%06d.SH" % (688000+j))
            amount = own if not j and i >= 15 else 100.
            rows.append([code, d, 10, 11, 9, 10, 10, amount, 100])
        pd.DataFrame(rows, columns="ts_code trade_date open high low close pre_close amount vol".split()).to_csv(
            daily / (d + ".csv"), index=False)
    return days


@pytest.mark.parametrize("same,other,own,expected", [(20, 0, 60, True), (19, 51, 60, False), (50, 0, 105, False)])
def test_only_earlier_traded_same_board_days(tmp_path, same, other, own, expected):
    days = _days(tmp_path, same, other, own)
    result = a_turnover.a_turnover_limited(tmp_path, days, PREV, DAY, A)
    assert bool(result) == expected
    (tmp_path / "daily" / (DAY + ".csv")).write_text("未来数据不能读取")
    assert bool(a_turnover.a_turnover_limited(tmp_path, days, PREV, DAY, A)) == expected
    with pytest.raises(ValueError):
        a_turnover.a_turnover_limited(tmp_path, days, days[-3], DAY, A)
    path = tmp_path / "daily" / (PREV + ".csv")
    frame = pd.read_csv(path)
    pd.concat([frame, frame.iloc[:1]]).to_csv(path, index=False)
    with pytest.raises(ValueError, match="不唯一"):
        a_turnover.a_turnover_limited(tmp_path, days, PREV, DAY, A)


def test_qualification_strict_comparison_and_nearest_peers():
    peers = [(str(k), (100, 1, 1)) for k in range(50)] + [(str(k), (100, 2, .1)) for k in range(50, 150)]
    assert not a_turnover.below_peers((100, 1, .9), peers)
    assert a_turnover.below_peers((100, 1, .899), reversed(peers))
    assert not a_turnover.below_peers((100, 1, 1), [(str(k), (100, 1, 2)) for k in range(55)])
    assert a_turnover._info([100]*15+[60]*5, [1]*5)[2] == .75
    assert a_turnover._info([100]*15+[60]*4+[float("nan")], [1]*5) is None
    assert a_turnover._info([100]*10+[0]*5+[60]*5, [1]*5) is None
    assert a_turnover._info([0]*6+[100]*14, [1]*5) is None


@pytest.fixture
def limited(session, monkeypatch):
    session.config["a_turnover_limit_enabled"] = True
    check = Mock(return_value=True)
    monkeypatch.setattr(a_turnover, "a_turnover_limited", check)
    return check


@pytest.mark.parametrize("with_l,l_ok,l_target", [(True, True, .597), (True, False, .25), (False, False, 0)])
def test_limit_survives_auction_and_restart_without_reallocating(session, limited, with_l, l_ok, l_target):
    if with_l:
        session.signal(l_allowed=l_ok)
    else:
        session.signal_path.unlink()
    row = session.resize()
    assert row.live_target_amount == row.live_hard_cap_amount == .30 * ASSET
    assert row.live_min_acceptable_amount == pytest.approx(.30 * ASSET * .80 / .825)
    jobs.job_premarket_buy()
    [pending] = state.load_pending_buys()
    [item] = state._pov_load_state()["items"]
    lock = pending["al_allocation"]
    assert lock == item["al_allocation"]
    assert lock["a_turnover"] == "LIMIT" and lock["target"] == lock["hard"] == .30 * ASSET
    assert lock["a_reserved"] == pytest.approx((.398 if with_l else .85)*ASSET)
    [order] = session.adapter.orders
    assert 0 < order.quantity * order.price <= .30 * ASSET
    limited.return_value = False
    assert session.resize().live_hard_cap_amount == .30 * ASSET
    if with_l:
        assert session.opening_budget()["amount"] == pytest.approx(ASSET * l_target)
        buy_l.job_l_premarket_buy()
        assert state._l_load_state()["items"][0]["target_amount"] == pytest.approx(ASSET * l_target)


@pytest.mark.parametrize("mode,mult,target", [("REDUCED",1.,.2),("REDUCED",.3,.06),("FULL",.3,.2475)])
def test_never_raise_or_cut_small_budget_twice(session, limited, mode, mult, target):
    session.mode, session.streak = mode, mult
    session.signal_path.unlink()
    row = session.resize()
    assert row.live_target_amount == pytest.approx(ASSET * target)
    assert row.live_hard_cap_amount == pytest.approx(ASSET * (target + .025))
    limited.assert_not_called()


def test_partial_cost_and_recovered_pov(session, limited):
    assert _recover(session)
    [item] = state._pov_load_state()["items"]
    assert item["target_actual_amount"] == .30 * ASSET
    session.hold("A", A, 42_000, DAY)
    session.broker[0].cost_price = 10.
    submit = _slice(session, item)
    submit.assert_called_once()
    args = submit.call_args.args
    assert args[5] == 42_000
    assert 0 < args[7] * args[11] <= ASSET * .3 - args[5]


@pytest.mark.parametrize("key", ["day", "hard", "asset", "code"])
def test_corrupt_pending_and_pov_do_not_order(session, limited, key):
    jobs.job_premarket_buy()
    [pending] = state.load_pending_buys()
    [item] = state._pov_load_state()["items"]
    if key == "asset":
        session.adapter.account["total_asset"] = 0
    elif key == "hard":
        pending["entry_hard_cap_amount"] = item["hard_cap_amount"] = .85 * ASSET
    else:
        field = "a_code" if key == "code" else "day"
        pending["al_allocation"][field] = item["al_allocation"][field] = "invalid"
    assert buy._resubmit_premarket_buy(pending, {}, session.config) is None
    _slice(session, item).assert_not_called()
    assert len(session.adapter.orders) == 1


def test_missing_table_protects_only_a_and_does_not_open_an_ineligible_order(session, limited):
    limited.side_effect = FileNotFoundError("missing trading session")
    with pytest.raises(plans.AllocationError, match="无法核实"):
        session.resize()
    jobs.job_premarket_buy()
    assert not session.adapter.orders
    limited.side_effect = None
    session.adapter.account["available_cash"] = .32 * ASSET
    assert session.resize().round_lot_shares == 0


def test_replay_unchanged_reference_and_other_legs():
    def run(leg, check):
        book = {}
        def fill(*args):
            return D2, 10., 0.
        _, trades = replay_ace_m_l(DAYS, {D1: [_plan(leg, A)]}, {}, {}, fill, {D1: [L]}, fill, {},
                                   reference_out=book, a_turnover=check, cash0=1e6,
                                   commission_rate=0., minimum_commission=0., transfer_rate=0.)
        return book, trades
    check = Mock(return_value=True)
    ref, old = run("A", None)
    now, new = run("A", check)
    assert ref == now
    assert old.weight.tolist() == pytest.approx([.398, .597])
    assert new.weight.tolist() == pytest.approx([.3, .597])
    check.assert_called_once()
    check.reset_mock()
    run("C", check)
    check.assert_not_called()


def test_halt_archive_keeps_in_memory_records_and_nulls():
    frame = pd.DataFrame([dict(ts_code=A, pre_close=23.5, up_limit=28.2, suspend_timing=float("nan")),
                          dict(ts_code=L, pre_close=1., up_limit=1.2, suspend_timing="")])
    assert json.loads(json.dumps(_records(frame), allow_nan=False)) == json.loads(frame.to_json(orient="records"))


def test_live_table_to_order_budget_in_memory(session, tmp_path):
    raw = tmp_path / "data" / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    days = _days(raw)
    session.config["a_turnover_limit_enabled"] = True
    # 不访问券商，定仓、首单和恢复都经过真实交易日历窗口及缩量计算。
    with patch_daemon("PROJECT_ROOT", tmp_path), patch_daemon("_load_calendar", lambda: (set(days), DAY)):
        assert session.resize().live_target_amount == .30 * ASSET
        jobs.job_premarket_buy()
        [order] = session.adapter.orders
        assert 0 < order.quantity * order.price <= .3 * ASSET
        assert state._pov_load_state()["items"][0]["hard_cap_amount"] == .3 * ASSET


def test_switched_off_control_preserves_prior_target(session, limited):
    session.config["a_turnover_limit_enabled"] = False
    assert session.resize().live_target_amount == pytest.approx(ASSET * .398)
    limited.assert_not_called()
