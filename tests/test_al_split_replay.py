"""单账户回放用独立手算金额验证 A/L 同日分仓，含整手、在仓占款和连亏。"""

import pytest

from src.ace_m_replay import UnsettledReplayOutcome, replay_ace_m_l


D1, D2, D3, D4 = DAYS = ("20261207", "20261208", "20261209", "20261210")
A, L, M, OTHER = "300001.SZ", "300002.SZ", "300003.SZ", "300004.SZ"


def _plan(leg="A", code=A, *, exit_date=D2, opened=True, ret=0.0):
    return {
        "strategy_leg": leg, "ts_code": code, "position_opened": opened,
        "outcome_observable": True, "status": "OK", "entry_price": 10.0,
        "stock_return_before_fees": ret, "exit_date": exit_date,
    }


def _trades(plans, picks, *, gates=None, normal=True, l_ok=True, l_outcome=None, m_candidates=None, m_outcome=None):
    _, trades = replay_ace_m_l(
        DAYS, plans, {d: normal for d in DAYS} | (gates or {}), m_candidates or {}, m_outcome or (lambda c, d: None),
        picks, l_outcome or (lambda c, d: (DAYS[DAYS.index(d) + 1], 10.0, 0.0)),
        l_ok if isinstance(l_ok, dict) else {d: l_ok for d in DAYS}, cash0=1_000_000.0,
        commission_rate=0.0, minimum_commission=0.0, transfer_rate=0.0,
        stamp_schedule=[{"start_date": "19000101", "end_date": "99991231", "rate": 0.0}],
    )
    return trades


@pytest.mark.parametrize("normal,l_ok,weights", [
    (True, True, [0.398, 0.597]),
    (True, False, [0.398, 0.25]),
    (False, True, [0.20, 0.60]),
    (False, False, [0.20, 0.25]),
])
def test_split_four_gate_states(normal, l_ok, weights):
    t = _trades({D1: [_plan(), _plan("C", OTHER)]}, {D1: [L]}, normal=normal, l_ok=l_ok)
    assert t.leg.tolist() == ["A", "L"]
    assert t.weight.tolist() == pytest.approx(weights)


@pytest.mark.parametrize("outcome", [None, UnsettledReplayOutcome("NO_QUOTE")])
def test_l_unfilled_or_unknown_does_not_enlarge_a_or_promote_another_l(outcome):
    called = []

    def execute(code, day):
        called.append((code, day))
        return outcome

    t = _trades({D1: [_plan()]}, {D1: [L, OTHER]}, l_outcome=execute)
    assert called == [(L, D1)]
    assert t.leg.tolist() == ["A"]
    assert t.weight.tolist() == pytest.approx([0.398])


def test_a_unfilled_does_not_erase_the_l_budget():
    t = _trades({D1: [_plan(opened=False)]}, {D1: [L]})
    assert t.leg.tolist() == ["L"]
    assert t.weight.tolist() == pytest.approx([0.597])


@pytest.mark.parametrize("leg", ["C"])  # E 于2026-12-18删除
def test_only_a_changes_relative_to_l(leg):
    t = _trades({D1: [_plan(leg)]}, {D1: [L]})
    assert t.leg.tolist() == [leg, "L"]
    assert t.weight.tolist() == pytest.approx([0.70, 0.25])


@pytest.mark.parametrize("a_code,l_code", [
    (A, A), (A, "300001"), ("300001", A), ("920222.BJ", "920222"),
])
def test_same_symbol_keeps_a_and_does_not_replace_l(a_code, l_code):
    t = _trades({D1: [_plan(code=a_code)]}, {D1: [l_code, L]})
    assert t.leg.tolist() == ["A"]
    assert t.weight.tolist() == pytest.approx([0.70])


def test_same_symbol_unfilled_a_never_transfers_to_l():
    t = _trades({D1: [_plan(opened=False)]}, {D1: ["300001", L]})
    assert t.empty


@pytest.mark.parametrize("gate,weights", [(True, [0.25, 0.70]), (False, [0.60, 0.395])])
def test_old_l_at_exit_day_is_held_and_no_new_split(gate, weights):
    # 停手期买的 L 占 60%，次日恢复正常期的 A 只剩 99.5% − 60%。
    t = _trades({D2: [_plan(exit_date=D3)]}, {D1: [L], D2: [OTHER]}, gates={D1: gate})
    assert t.leg.tolist() == ["L", "A"]
    assert t.weight.tolist() == pytest.approx(weights)


@pytest.mark.parametrize("entry,legs,weights", [
    (2300.0, ["L", "M", "L"], [0.25, 0.69, 0.305]),
    (3800.0, ["L", "M", "A", "L"], [0.25, 0.38, 0.018, 0.597]),
])
def test_m_carry_reserves_l_before_limiting_a(entry, legs, weights):
    # 第三天旧 L 已平，旧 M 仍在仓。M 占69%时只剩30.5%给 L，M 占38%时先给 L 留59.7%。
    # 首日 L 自停仍为 25%，使 M 有机会占到 69%。第三天 L 恢复，仍应保护 L 的优先额度。
    t = _trades({D3: [_plan(exit_date=D4)]}, {D1: [OTHER], D3: [L]}, l_ok={D1: False, D3: True},
                m_candidates={D1: [M]}, m_outcome=lambda c, d: (D4, entry, 0.0))
    assert t.leg.tolist() == legs
    assert t.weight.tolist() == pytest.approx(weights)


@pytest.mark.parametrize("code", [M, "300003"])
def test_m_same_symbol_never_creates_an_al_split_or_double_buy(code):
    t = _trades({D2: [_plan(code=code, exit_date=D3)]}, {D2: [L]},
                m_candidates={D1: [M]}, m_outcome=lambda c, d: (D3, 5000.0, 0.0))
    assert t.leg.tolist() == ["M", "L"]
    assert t.weight.tolist() == pytest.approx([0.5, 0.25])


def test_m_holding_same_as_l_excludes_l_before_splitting_a():
    t = _trades({D2: [_plan(exit_date=D3)]}, {D2: ["300003", OTHER]},
                m_candidates={D1: [M]}, m_outcome=lambda c, d: (D3, 5000.0, 0.0))
    assert t.leg.tolist() == ["M", "A"]
    assert t.weight.tolist() == pytest.approx([0.5, 0.495])


def test_streak_scales_each_budget_once_after_both_losses_are_settled():
    # 第一天 A、L 各亏10%，第三天可用基数 900500 元。预算分别 107519.70、161279.55 元。
    t = _trades({D1: [_plan(ret=-0.1)], D3: [_plan(exit_date=D4)]}, {D1: [L], D3: [L]},
                l_outcome=lambda c, d: (D2, 10.0, -0.1) if d == D1 else (D4, 10.0, 0.0))
    assert t.leg.tolist() == ["A", "L", "A", "L"]
    assert t.weight.tolist() == pytest.approx([0.398, 0.597, 107_000 / 900_500, 161_000 / 900_500])


def test_l_self_stop_then_streak_scales_base_once_to_seven_and_a_half_percent():
    # 首日 A 39.8%、L 25% 各亏 10%，第三日成本权益 935200 元，L 预算 70140 元。
    t = _trades({D1: [_plan(ret=-0.1)], D3: [_plan(exit_date=D4)]}, {D1: [L], D3: [L]},
                l_ok=False, l_outcome=lambda c, d: (D2, 10.0, -0.1) if d == D1 else (D4, 10.0, 0.0))
    assert t.leg.tolist() == ["A", "L", "A", "L"]
    assert t.weight.tolist() == pytest.approx([0.398, 0.25, 111_000 / 935_200, 70_000 / 935_200])
