"""分级只给正式组合；不改影子账、C/L 参考池和其他策略的原始候选。"""
import pytest
from src.ace_m_replay import replay_ace_m_l
from tests.test_al_split_replay import _plan, DAYS, D1, D2, A, L, M, OTHER


def _run(proof, plans=None, picks=None, m=None):
    book = {}
    def fill(*args):
        return D2, 10., 0.
    _, trades = replay_ace_m_l(
        DAYS, {D1: plans or [_plan("C", A), _plan("E", OTHER)]}, {}, {D1: m or []}, fill,
        {D1: picks or []}, fill, {}, c_risks=proof, reference_out=book,
        cash0=1_000_000., commission_rate=0., minimum_commission=0., transfer_rate=0.)
    return trades, book


@pytest.mark.parametrize("proof", [{}, {(D1,A):"UNKNOWN"}, {(D1,A):"BLOCK"}, {(D2,A):"NORMAL"}])
def test_replay_keeps_the_reference_and_prevents_same_stock_fallback(proof):
    picks = [A, OTHER]
    m = [A, M]
    _, reference = _run(None, picks=picks, m=m)
    trades, book = _run(proof, picks=picks, m=m)
    assert reference == book and book["C"]
    assert trades.ts_code.tolist() == [M]
    assert picks == [A, OTHER] and m == [A, M]


def test_limit_does_not_enlarge_l_and_has_no_effect_on_a():
    t, b = _run({(D1,A):"LIMIT"}, picks=[L])
    assert t.leg.tolist() == ["C","L"]
    assert t.weight.tolist() == pytest.approx([.10,.17])
    assert _run(None, picks=[L])[1] == b
    t, _ = _run({(D1,A):"BLOCK"}, plans=[_plan("A", OTHER), _plan("C", A)])
    assert t.ts_code.tolist() == [OTHER]
    assert t.weight.tolist() == pytest.approx([.825])
