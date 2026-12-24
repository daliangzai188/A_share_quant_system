"""C/L、M/L 新分仓的组合级回放，按独立手算校验计划时点、已结算基准和持仓。"""
from __future__ import annotations

from unittest.mock import Mock

import pytest

from src.ace_m_replay import UnsettledReplayOutcome, cl_reference_payload, replay_ace_m_l
from src.portfolio_ace_m import CL_REFERENCE_VERSION, cl_preference, cl_preference_from_plan


DAYS = ("20261201", "20261202", "20261203", "20261204", "20261207", "20261208",
        "20261209", "20261210", "20261211", "20261214", "20261215", "20261216")
C, L, M = "300001.SZ", "300002.SZ", "300003.SZ"
OPEN = DAYS[6]
NEXT = DAYS[7]
SIGNAL = DAYS[5]


def c_plan(i=0, ret=0.0, **kw):
    return dict({"strategy_leg": "C", "ts_code": C, "position_opened": True,
                 "outcome_observable": True, "status": "OK", "entry_price": 10.0,
                 "stock_return_before_fees": ret, "exit_date": DAYS[i + 1]}, **kw)


def fill(code, day):
    return DAYS[DAYS.index(day) + 1], 10.0, 0.0


def replay(*, ace=None, m=None, l=None, m_fill=fill, l_fill=fill, gates=None, l_ok=None,
           days=DAYS, book=None, commission=0.0):
    _, trades = replay_ace_m_l(
        days, ace or {}, gates or {}, m or {}, m_fill, l or {}, l_fill, l_ok or {},
        reference_out=book, cash0=40_000_000.0, commission_rate=commission, minimum_commission=0.0,
        transfer_rate=0.0, stamp_schedule=[{"rate": 0.0}],
    )
    return trades


def cl_history(c_losses=False):
    """先做三轮独立结算，最后一轮两腿都赚钱，不触发连亏。"""
    ace, picks, outcomes = {}, {}, {}
    for i, ret in zip((0, 2, 4), (-0.12, -0.10, 0.02)):
        day = DAYS[i]
        ace[day] = [c_plan(i, ret if c_losses else 0.02)]
        picks[day] = [L]
        outcomes[day] = (DAYS[i + 1], 10.0, 0.02 if c_losses else ret)
    ace[OPEN], picks[OPEN], outcomes[OPEN] = [c_plan(6)], [L], (NEXT, 10.0, 0.0)
    return ace, picks, outcomes


@pytest.mark.parametrize("c_losses, normal, l_allowed, weights", [
    (False, True, True, [0.597, 0.398]),
    (True, True, True, [0.398, 0.597]),
    (False, True, False, [0.70, 0.25]),
    (False, False, True, [0.200, 0.600]),
    (True, False, False, [0.200, 0.250]),
])
def test_cl_split_only_after_three_closed_per_leg_and_both_normal(c_losses, normal, l_allowed, weights):
    ace, picks, outcomes = cl_history(c_losses)
    book = {}
    trades = replay(ace=ace, l=picks, l_fill=lambda c, day: outcomes[day], book=book,
                    gates={OPEN: normal}, l_ok={OPEN: l_allowed}, m={OPEN: [M]})
    assert trades.leg.tolist() == ["C", "L"] * 4
    assert trades.weight.tolist() == pytest.approx([0.70, 0.25] * 3 + weights, abs=0.00005)
    ref = cl_reference_payload(book, SIGNAL, OPEN)
    assert ref["C_count"] == ref["L_count"] == 3
    assert ref["preference"] == ("L" if c_losses else "C")


@pytest.mark.parametrize("c_opened, l_fills, same_code, legs, weights", [
    (True, False, False, ["C"], [0.597]),
    (False, True, False, ["L"], [0.398]),
    (True, True, True, ["C"], [0.70]),
    (False, True, True, [], []),
])
def test_cl_no_reallocation_or_same_stock_fallback(c_opened, l_fills, same_code, legs, weights):
    ace, picks, outcomes = cl_history()
    ace[OPEN][0]["position_opened"] = c_opened
    if same_code:
        picks[OPEN] = ["300001", L]  # 无后缀的 C 同票，不允许改买第二名。
    if not l_fills:
        outcomes[OPEN] = None
    trades = replay(ace=ace, l=picks, l_fill=lambda c, d: outcomes[d], m={OPEN: [M]})
    today = trades[trades.action_date == OPEN]
    assert today.leg.tolist() == legs
    assert today.weight.tolist() == pytest.approx(weights, abs=0.00005)


def test_cl_reference_stays_on_original_portfolio_even_if_new_split_changes_fills():
    ace, picks, outcomes = cl_history(c_losses=True)
    # 故意用高价放大整手差异。第四次 L 在原组合不到一手，新分仓能买并大亏。
    # 第五次只看原组合，否则 L 的这笔大亏会反过来把偏好改成 C。
    ace[OPEN][0]["stock_return_before_fees"] = 0.05
    outcomes[OPEN] = (NEXT, 80_000.0, -0.7)
    ace[DAYS[8]], picks[DAYS[8]], outcomes[DAYS[8]] = [c_plan(8)], [L], (DAYS[9], 10.0, 0.01)
    book = {}
    quotes = Mock(side_effect=lambda code, day: outcomes[day])
    trades = replay(ace=ace, l=picks, l_fill=quotes, book=book)
    assert trades[(trades.action_date == OPEN) & (trades.leg == "L")].ret.iloc[0] == pytest.approx(-0.7)
    assert OPEN not in [row["action_date"] for row in book["L"]]
    assert trades[trades.action_date == DAYS[8]].weight.tolist() == pytest.approx([0.398, 0.597], abs=0.0001)
    assert quotes.call_count == len(picks)  # 两遍取到同一份成交结果，不二次调用行情。


def test_reference_net_returns_include_fees():
    book = {}
    replay(ace={DAYS[0]: [c_plan()]}, l={DAYS[0]: [L]}, book=book, commission=0.001)
    for leg in ("C", "L"):
        assert book[leg][0]["ret"] == pytest.approx(0.999 / 1.001 - 1)


@pytest.mark.parametrize("normal, l_allowed, weights", [
    (True, True, [0.25, 0.44775]),
    (True, False, [0.25, 0.70]),
    (False, True, [0.60, 0.395]),
    (False, False, [0.25, 0.70]),
])
def test_ml_gate_states_and_m_skips_first_l_ticker(normal, l_allowed, weights):
    trades = replay(m={OPEN: ["300002", M]}, l={OPEN: [L]}, gates={OPEN: normal}, l_ok={OPEN: l_allowed})
    assert trades.ts_code.tolist() == [L, M]
    assert trades.weight.tolist() == pytest.approx(weights)


@pytest.mark.parametrize("result", [
    None, UnsettledReplayOutcome("ENTRY_DATA_MISSING"), UnsettledReplayOutcome("SELL_UNRESOLVED", 10.0),
])
def test_ml_locked_even_without_l_fill_or_with_missing_open(result):
    trades = replay(m={OPEN: ["300002", M]}, l={OPEN: [L]}, l_fill=lambda c, d: result)
    assert trades.ts_code.tolist() == [M]
    assert trades.weight.tolist() == pytest.approx([0.44775])
    same = replay(m={OPEN: ["300002"]}, l={OPEN: [L]}, l_fill=lambda c, d: result)
    assert same.empty


def test_ml_losing_streak_scales_both_once():
    trades = replay(ace={DAYS[0]: [c_plan(ret=-0.10)]}, l={DAYS[0]: [L], OPEN: [L]},
                    l_fill=lambda c, d: (DAYS[1], 10.0, -0.1) if d == DAYS[0] else fill(c, d),
                    m={OPEN: [M]})
    assert trades.leg.tolist() == ["C", "L", "L", "M"]
    assert trades.weight.tolist()[-2:] == pytest.approx([0.075, 0.134325], abs=0.00005)


def test_existing_l_does_not_trigger_joint_rule_or_reenter_on_exit_day():
    trades = replay(l={DAYS[0]: [L], DAYS[1]: [L], DAYS[2]: [L]}, m={DAYS[1]: [M]})
    assert trades.action_date.tolist() == list(DAYS[:3])
    assert trades.leg.tolist() == ["L", "M", "L"]
    assert trades.weight.tolist() == pytest.approx([0.25, 0.70, 0.25])


def test_unresolved_l_and_m_hold_without_future_proceeds_or_reentry():
    future = Mock(return_value=(DAYS[8], 10.0, 2.0))
    book = {}
    trades = replay(days=DAYS[:5], m={d: [M] for d in DAYS}, l={d: [L] for d in DAYS},
                    m_fill=future, l_fill=future, book=book)
    assert trades.empty and book == {"C": [], "L": []}
    assert future.call_count == 2


def test_unresolved_c_holds_without_future_proceeds_or_reentry():
    book = {}
    trades = replay(days=DAYS[:5], ace={DAYS[0]: [c_plan(exit_date=DAYS[8], ret=2.0)], DAYS[2]: [c_plan(2)]},
                    m={DAYS[1]: [M]}, book=book)
    assert trades.empty and book["C"] == []


def rows(*returns):
    return [dict(action_date=DAYS[2 * i], exit_date=DAYS[2 * i + 1], ret=ret) for i, ret in enumerate(returns)]


def plan_for(ref):
    return {"signal_date": SIGNAL, "planned_buy_date": OPEN, "cl_reference": ref}


def test_payload_uses_last_three_including_signal_day_but_never_future_exit():
    book = {"C": rows(-0.9, 0.01, -0.02, 0.02, -0.5), "L": rows(0.01, -0.03, 0.01, 0.03, 0.02)}
    ref = cl_reference_payload(book, NEXT, DAYS[8])
    assert ref["version"] == CL_REFERENCE_VERSION
    assert ref["C_count"] == ref["L_count"] == 4
    assert ref["C"] == book["C"][1:4] and ref["L"] == book["L"][1:4]
    assert ref["preference"] == "C"


@pytest.mark.parametrize("c, l, expected", [
    ([], [], ""), ([0.01, 0.02], [-1, 0.01, 0.02], ""),
    ([-0.01, 0.5, 0], [-0.01, 0, 0], ""),
    ([0.01, 0.02, 0.01], [-1, 1, 1], "C"),
    ([-0.07, 0.99, 0.99], [-0.04, -0.04, 0], "L"),
])
def test_valid_empty_short_tied_and_unequal_history(c, l, expected):
    ref = cl_reference_payload({"C": rows(*c), "L": rows(*l)}, SIGNAL, OPEN)
    assert cl_preference(c, l) == cl_preference_from_plan(plan_for(ref), SIGNAL, OPEN) == expected


@pytest.mark.parametrize("corrupt", [
    lambda p, r: p.pop("cl_reference"),
    lambda p, r: p.update(signal_date=OPEN),
    lambda p, r: p.update(planned_buy_date=SIGNAL),
    lambda p, r: r.update(version="old"),
    lambda p, r: r.update(version="ace3_al60_l25_pre_clml_v1"),  # 旧版含 E 的基准
    lambda p, r: r.update(signal_date=DAYS[4]),
    lambda p, r: r.update(planned_buy_date=NEXT),
    lambda p, r: r.update(C_count=True),
    lambda p, r: r.update(L_count=-1),
    lambda p, r: r.update(C_count=1),
    lambda p, r: r["C"].pop(),
    lambda p, r: r["L"].reverse(),
    lambda p, r: r["C"][1].update(action_date=DAYS[1]),
    lambda p, r: r["L"][0].update(action_date=DAYS[1]),
    lambda p, r: r["C"][2].update(exit_date=OPEN),
    lambda p, r: r["C"][0].update(exit_date="bad-date"),
    lambda p, r: r["L"][0].pop("ret"),
    lambda p, r: r["L"][0].update(ret=False),
    lambda p, r: r["C"][0].update(ret=float("nan")),
    lambda p, r: r["C"][0].update(ret=float("inf")),
    lambda p, r: r["C"][0].update(ret=-1.1),
    lambda p, r: r.update(preference="L"),
])
def test_bad_or_missing_reference_cannot_silently_fall_back(corrupt):
    ref = cl_reference_payload({"C": rows(0, 0, 0), "L": rows(-0.01, 0, 0)}, SIGNAL, OPEN)
    plan = plan_for(ref)
    corrupt(plan, ref)
    with pytest.raises(ValueError):
        cl_preference_from_plan(plan, SIGNAL, OPEN)


@pytest.mark.parametrize("gates,weights", [({}, [0.44775, 0.70]), ({OPEN: False}, [0.395, 0.395])])
def test_unsettled_l_reserves_old_position_after_other_joint_order_closes(gates, weights):
    # 第一次 M 限 44.775%，退出后 L 仍未结算，第二次 M 扣旧仓 25% 后仍够 70%。
    # 停手期买的 L 占 60%，不走 M、L 分仓，前后两次 M 都只剩 99.5% − 60%。
    unsettled = Mock(return_value=UnsettledReplayOutcome("SELL_UNRESOLVED", 10.0))
    trades = replay(l={OPEN: [L], DAYS[8]: [C]}, m={OPEN: [L, M], DAYS[8]: [L, M]},
                    l_fill=unsettled, gates=gates)
    assert unsettled.call_count == 1
    assert trades.ts_code.tolist() == [M, M]
    assert trades.weight.tolist() == pytest.approx(weights)


@pytest.mark.parametrize("bad_date", [SIGNAL, DAYS[4], "2026xxxx", "", None])
def test_payload_rejects_invalid_buy_date_or_buy_on_signal_day(bad_date):
    with pytest.raises(ValueError):
        cl_reference_payload({"C": [], "L": []}, SIGNAL, bad_date)


def test_payload_never_uses_unsettled_outcome_to_break_a_tie():
    # 已有三笔全为非负收益，第四笔尚未平仓，不能提前改变分仓。
    book = {"C": rows(0, 0.02, 0.01, -0.8), "L": rows(0, 0.03, 0.01, 0.04)}
    ref = cl_reference_payload(book, SIGNAL, OPEN)
    assert cl_preference_from_plan(plan_for(ref), SIGNAL, OPEN) == ""
    assert ref["C_count"] == ref["L_count"] == 3


def test_cl_streak_scales_each_target_once_with_full_history():
    ace, picks, outcomes = cl_history()
    ace[DAYS[4]][0]["stock_return_before_fees"] = -0.02
    outcomes[DAYS[4]] = (SIGNAL, 10.0, -0.05)
    trades = replay(ace=ace, l=picks, l_fill=lambda c, d: outcomes[d])
    assert trades[trades.action_date == OPEN].weight.tolist() == pytest.approx([0.1791, 0.1194], abs=0.00005)
