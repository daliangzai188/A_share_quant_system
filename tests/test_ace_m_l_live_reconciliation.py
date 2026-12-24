"""用小型可手算记录核对ACE+M+L：首选、漏单、同票、持仓证据及回放顺序。

只使用内存数据及pytest临时目录，不读实盘账本、不连接QMT、不发送通知。
"""
from __future__ import annotations

import json
from contextlib import ExitStack
from unittest.mock import patch

import pandas as pd
import pytest

from src.ace_m_replay import replay_ace_m_l
from src.equity_curve_stop import build_shadow_replay, gated_replay
from src.live_alignment import run_alignment
from src.review_triggers import CHECK_REPAIR_ACTION, alignment_triggers
from src.strategy_l import L_VERSION
from src.strategy_l_reference import LReference


START = "20261126"
NEXT = "20261127"
AFTER = "20261130"
L_CODE = "300100.SZ"
OTHER = "300200.SZ"
ACE_CODE = "000001.SZ"
LIVE_COLUMNS = ["entry_date", "ts_code", "strategy_leg", "name", "execution_status",
                "exit_date", "entry_fill_amount"]


def _buy(day, code=L_CODE, leg="L", *, status="持仓中", exit_date="", name="测试"):
    return dict(zip(LIVE_COLUMNS, [day, code, leg, name, status, exit_date, 20_000.0]))


def _live(*rows):
    return pd.DataFrame(rows, columns=LIVE_COLUMNS)


def _replay(*rows):
    return pd.DataFrame([
        {"action_date": day, "ts_code": code, "strategy_leg": leg, "position_opened": True}
        for day, code, leg in rows
    ], columns=["action_date", "ts_code", "strategy_leg", "position_opened"])


def _first(code=L_CODE, *, opening=10.0, upper=12.0):
    return {"ts_code": code, "buy_open": opening, "buy_limit_up": upper}


class LDays:
    def __init__(self, by_day):
        self.by_day = by_day

    def __call__(self, day):
        return self.by_day.get(day, {"status": "ERROR", "error": "当日缓存缺失", "first": None})

    def buy_days(self, start, end):
        return sorted(day for day in self.by_day if start <= day <= end)


def _reference(first=None, day=START):
    return LDays({day: {"status": "OK", "error": "", "first": first}})


def _check(live, reference, *, replay=None, plans=None, l_start=START, m_candidates=(), end=AFTER):
    return alignment_triggers(
        _replay() if replay is None else replay, live, stop_dates=set(), start=START, end=end,
        ace_m_start="20261113", ace_m_l_start=l_start, l_reference=reference,
        ace_plan_codes=plans,
        m_reference=lambda _day: {"status": "OK", "error": "", "candidates": list(m_candidates)},
    )


def _keys(triggers):
    return {trigger.key for trigger in triggers}


def test_l_first_pick_matches_and_split_fills_are_not_two_stocks():
    rows = _live(_buy(START), _buy(START))
    assert _check(rows, _reference(_first())) == []


def test_l_cannot_replace_locked_first_pick_with_second():
    triggers = _check(_live(_buy(START, OTHER)), _reference(_first(opening=12.0)))
    assert _keys(triggers) == {f"alignment:l_extra:{START}:{OTHER}"}
    assert "只买首选" in triggers[0].detail
    assert L_CODE in triggers[0].detail


def test_l_buy_without_a_plan_is_an_extra_trade():
    assert _keys(_check(_live(_buy(START)), _reference())) == {f"alignment:l_extra:{START}:{L_CODE}"}


def test_l_reference_failure_is_unchecked_instead_of_a_false_extra_trade():
    reference = LDays({START: {"status": "ERROR", "error": "龙虎榜数据未取全", "first": None}})
    triggers = _check(_live(_buy(START)), reference)
    assert _keys(triggers) == {f"alignment:l_unchecked:{START}:{L_CODE}"}
    assert (triggers[0].category, triggers[0].action) == ("检查失效", CHECK_REPAIR_ACTION)
    assert "龙虎榜数据未取全" in triggers[0].detail


def test_l_st_first_pick_is_still_forbidden():
    keys = _keys(_check(_live(_buy(START, name="*ST测试")), _reference(_first())))
    assert keys == {f"alignment:l_st:{START}:{L_CODE}"}


def test_l_buyable_first_pick_without_fill_is_reported_as_missing():
    triggers = _check(_live(), _reference(_first()))
    assert _keys(triggers) == {f"alignment:l_missing:{START}:{L_CODE}"}
    assert "没成交" in triggers[0].detail
    assert "可用额度不够买一手" in triggers[0].detail


@pytest.mark.parametrize("first", [None, _first(opening=12.0), _first(opening=None), _first(upper=None)])
def test_l_missing_alert_requires_proof_first_pick_could_open(first):
    assert _check(_live(), _reference(first)) == []


def test_l_missing_is_excused_when_ace_plans_the_same_stock():
    assert _check(_live(), _reference(_first()), plans={START: {L_CODE}}) == []


def test_l_previous_position_on_its_exit_day_blocks_a_new_l_trade():
    old = _buy("20261125", OTHER, status="已平仓", exit_date=START)
    triggers = _check(_live(old, _buy(START)), _reference(_first()))
    assert _keys(triggers) == {f"alignment:l_overlap:{START}:{L_CODE}"}
    assert _check(_live(old), _reference(_first())) == []


def test_missing_holding_status_cannot_prove_l_overlap():
    rows = _live(_buy("20261125", OTHER), _buy(START)).drop(columns="execution_status")
    assert _check(rows, _reference(_first())) == []


def test_l_two_different_stocks_are_reported_as_multiple_buys():
    keys = _keys(_check(_live(_buy(START), _buy(START, OTHER)), _reference(_first())))
    assert keys == {f"alignment:l_multi:{START}", f"alignment:l_extra:{START}:{OTHER}"}


def test_l_cannot_buy_aces_actual_stock():
    rows = _live(_buy(START, L_CODE, "A"), _buy(START))
    triggers = _check(rows, _reference(_first()), replay=_replay((START, L_CODE, "A")))
    assert _keys(triggers) == {f"alignment:l_ace_same:{START}:{L_CODE}"}


def test_l_cannot_buy_aces_planned_stock_even_if_ace_did_not_fill():
    triggers = _check(_live(_buy(START)), _reference(_first()), plans={START: {L_CODE}})
    assert f"alignment:l_ace_same:{START}:{L_CODE}" in _keys(triggers)


def test_blocked_ace_signal_is_not_an_executable_same_stock_plan_for_l():
    old_ace = _buy("20261125", OTHER, "A", status="已平仓", exit_date=START)
    assert _check(_live(old_ace, _buy(START)), _reference(_first()), plans={START: {L_CODE}}) == []


def test_blocked_ace_signal_cannot_excuse_a_missing_l_trade():
    old_ace = _buy("20261125", OTHER, "A", status="已平仓", exit_date=START)
    triggers = _check(_live(old_ace), _reference(_first()), plans={START: {L_CODE}})
    assert _keys(triggers) == {f"alignment:l_missing:{START}:{L_CODE}"}


def test_l_cannot_buy_a_stock_still_held_by_m():
    old_m = _buy("20261125", L_CODE, "M", status="已平仓", exit_date=START)
    triggers = _check(_live(old_m, _buy(START)), _reference(_first()))
    assert f"alignment:l_m_same:{START}:{L_CODE}" in _keys(triggers)


def test_l_skipping_ms_still_held_stock_is_not_a_missing_trade():
    old_m = _buy("20261125", L_CODE, "M", status="已平仓", exit_date=START)
    assert _check(_live(old_m), _reference(_first())) == []


def test_m_closed_before_today_does_not_excuse_a_missing_l_trade():
    old_m = _buy("20261124", L_CODE, "M", status="已平仓", exit_date="20261125")
    assert _keys(_check(_live(old_m), _reference(_first()))) == {f"alignment:l_missing:{START}:{L_CODE}"}


def test_missing_m_holding_status_does_not_invent_l_same_stock_violation():
    rows = _live(_buy("20261125", L_CODE, "M"), _buy(START)).drop(columns="execution_status")
    assert _check(rows, _reference(_first())) == []


def test_l_rules_do_not_apply_before_the_configured_start():
    triggers = _check(_live(_buy(START)), _reference(_first()), l_start=NEXT)
    assert _keys(triggers) == {f"alignment:extra:{START}:{L_CODE}"}


def test_new_framework_forbids_m_when_ace_only_has_a_plan():
    candidate = {**_first(OTHER), "name": "M候选"}
    rows = _live(_buy(START, OTHER, "M"))
    new = _check(rows, _reference(), plans={START: {ACE_CODE}}, m_candidates=[candidate])
    assert _keys(new) == {f"alignment:m_beside_ace:{START}:{OTHER}"}
    assert _check(rows, _reference(), plans={START: {ACE_CODE}}, m_candidates=[candidate], l_start="") == []


def test_new_framework_detects_m_buying_l_stock():
    rows = _live(_buy(START), _buy(START, L_CODE, "M"))
    triggers = _check(rows, _reference(_first()), m_candidates=[{**_first(), "name": "M候选"}])
    assert _keys(triggers) == {f"alignment:m_l_same:{START}:{L_CODE}"}


# ── M 该买没买（2026-12-23起，只在 ACE+M+L 时段查）────────────────────────────
M1, M2 = "300301.SZ", "300302.SZ"


class MDays:
    """只给 START 一天候选单；buy_days 列出全部交易日，查了哪几天记在 asked。"""

    def __init__(self, candidates=(), *, status="OK"):
        self.result = {"status": status, "error": "" if status == "OK" else "日线缺失", "candidates": list(candidates)}
        self.asked = []

    def __call__(self, day):
        self.asked.append(day)
        return self.result if day == START else {"status": "OK", "error": "", "candidates": []}

    def buy_days(self, start, end):
        return [day for day in (START, NEXT, AFTER) if start <= day <= end]


def _m_candidate(code=M1, *, opening=10.0, upper=12.0, name="M候选"):
    return {"ts_code": code, "name": name, "buy_open": opening, "buy_limit_up": upper}


def _check_m(live=None, *, m=None, l_first=None, l_reference=None, plans=None, l_start=START, blocked=None):
    reference = LDays({day: {"status": "OK", "error": "", "first": l_first if day == START else None}
                       for day in (START, NEXT, AFTER)})
    return _keys(alignment_triggers(
        _replay(), _live() if live is None else live, stop_dates=set(), start=START, end=AFTER,
        ace_m_start="20261113", ace_m_l_start=l_start, l_reference=l_reference or reference, ace_plan_codes=plans,
        m_reference=m or MDays([_m_candidate()]), blocked_c_codes=blocked,
    ))


MISSING_M1 = {f"alignment:m_missing:{START}:{M1}"}


def test_m_buyable_candidate_without_fill_is_reported_as_missing():
    triggers = alignment_triggers(
        _replay(), _live(), stop_dates=set(), start=START, end=START, ace_m_start="20261113", ace_m_l_start=START,
        l_reference=_reference(), m_reference=MDays([_m_candidate()]))
    assert _keys(triggers) == MISSING_M1
    for words in ("没成交", "可用额度不够买一手", "收盘数据没核对通过", "重算"):
        assert words in triggers[0].detail


@pytest.mark.parametrize("live", [
    _live(_buy(START, M1, "M")),                                                     # 买了
    _live(_buy(START, ACE_CODE, "A")),                                               # 当天买了ACE
    _live(_buy("20261125", ACE_CODE, "C", status="已平仓", exit_date=START)),         # ACE旧仓当天才卖
    _live(_buy("20261125", M2, "M", status="已平仓", exit_date=START)),               # M旧仓当天才卖
])
def test_m_is_not_missing_when_it_bought_or_the_rules_forbid_it(live):
    assert not any("m_missing" in key for key in _check_m(live))


def test_m_is_not_missing_when_ace_only_has_a_plan():
    reference = MDays([_m_candidate()])
    assert _check_m(plans={START: {ACE_CODE}}, m=reference) == set()
    assert START not in reference.asked                       # 不该轮到M的日子不去重算候选单
    assert _check_m(plans={START: set()}) == MISSING_M1


@pytest.mark.parametrize("candidates", [
    [], [_m_candidate(opening=12.0)], [_m_candidate(opening=None)], [_m_candidate(upper=None)], [_m_candidate(name="*ST甲")],
])
def test_m_missing_alert_requires_a_candidate_that_could_be_bought(candidates):
    assert _check_m(m=MDays(candidates)) == set()


def test_m_missing_skips_unbuyable_candidates_and_names_the_next_one():
    second = _m_candidate(M2)
    for first in (_m_candidate(opening=12.0), _m_candidate(opening=None), _m_candidate(name="ST甲")):
        assert _check_m(m=MDays([first, second])) == {f"alignment:m_missing:{START}:{M2}"}
    both = MDays([_m_candidate(), second])
    assert _check_m(m=both, blocked={START: {M1}}) == {f"alignment:m_missing:{START}:{M2}"}   # 公告判红
    held_l = _live(_buy("20261125", M1, status="已平仓", exit_date=START))                     # L还拿着第一名
    assert _check_m(held_l, m=both) == {f"alignment:m_missing:{START}:{M2}"}
    keys = _check_m(m=both, l_first=_first(M1))                                               # 第一名是L当天首选
    assert keys == {f"alignment:m_missing:{START}:{M2}", f"alignment:l_missing:{START}:{M1}"}


def test_m_missing_needs_both_references_and_the_new_framework():
    assert _check_m(m=MDays([_m_candidate()], status="ERROR")) == set()
    broken = LDays({START: {"status": "ERROR", "error": "龙虎榜数据未取全", "first": None}})
    assert _check_m(l_reference=broken) == set()              # 不知道L首选是谁，不能断定M漏单
    assert _check_m(l_start="") == set()


def test_l_real_reference_returns_first_only_and_missing_cache_is_unchecked(tmp_path):
    reference = LReference(tmp_path)
    triggers = _check(_live(_buy(START)), reference)
    assert _keys(triggers) == {f"alignment:l_unchecked:{START}:{L_CODE}"}
    cache = tmp_path / "reports" / "strategy_l" / "l_picks_cache.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({"l_version": L_VERSION, "picks": {START: [L_CODE, OTHER]}}), encoding="utf-8")
    daily = tmp_path / "data" / "raw" / "daily"
    daily.mkdir(parents=True)
    pd.DataFrame([{"ts_code": L_CODE, "open": 12.0, "close": 12.0, "pre_close": 10.0, "vol": 1000}]).to_csv(
        daily / f"{START}.csv", index=False)
    reference = LReference(tmp_path)
    assert reference(START)["first"] == _first(opening=12.0)
    assert reference.buy_days(START, AFTER) == [START]
    assert _check(_live(), reference) == []


def _ace_plan(code=ACE_CODE, *, opened=True):
    return {"strategy_leg": "A", "ts_code": code, "position_opened": opened, "outcome_observable": True,
            "status": "OK", "entry_price": 10.0, "stock_return_before_fees": 0.0,
            "exit_date": NEXT, "position_open_until": NEXT}


def _simulate(*, ace_plans=None, ace_allowed=None, l_picks=None, l_outcome=None, m_candidates=None):
    outcome = lambda _code, _day: (NEXT, 10.0, 0.0)
    return replay_ace_m_l(
        [START, NEXT, AFTER], ace_plans or {}, ace_allowed or {}, m_candidates or {}, outcome,
        l_picks or {}, l_outcome or outcome, {}, cash0=100_000.0, commission_rate=0.0,
        minimum_commission=0.0, transfer_rate=0.0,
        stamp_schedule=[{"start_date": "19000101", "end_date": "99991231", "rate": 0.0}],
    )


def test_replay_obeys_ace_then_l_and_blocks_m_beside_ace():
    equity, trades = _simulate(ace_plans={START: [_ace_plan()]}, l_picks={START: [L_CODE]},
                               m_candidates={START: [OTHER]})
    assert list(zip(trades["leg"], trades["ts_code"])) == [("A", ACE_CODE), ("L", L_CODE)]
    # 10元、100股整手，A 39,800元买39,000元，L 59,700元买59,000元。
    assert trades["weight"].tolist() == pytest.approx([0.39, 0.59])
    assert equity.tolist() == pytest.approx([100_000.0] * 3)


def test_replay_does_not_promote_second_l_pick_when_first_is_unbuyable():
    calls = []

    def outcome(code, day):
        calls.append((code, day))
        return None if code == L_CODE else (NEXT, 10.0, 0.0)

    _equity, trades = _simulate(l_picks={START: [L_CODE, OTHER]}, l_outcome=outcome)
    assert trades.empty
    assert calls == [(L_CODE, START)]


def test_replay_l_same_as_failed_ace_plan_is_not_bought_as_a_fallback():
    _equity, trades = _simulate(ace_plans={START: [_ace_plan(L_CODE, opened=False)]},
                                l_picks={START: [L_CODE, OTHER]})
    assert trades.empty


def test_replay_does_not_treat_ace_signal_blocked_by_old_holding_as_a_new_plan():
    plans = {START: [_ace_plan()], NEXT: [_ace_plan(L_CODE)]}
    _equity, trades = _simulate(ace_plans=plans, l_picks={NEXT: [L_CODE]},
                                l_outcome=lambda _code, _day: (AFTER, 10.0, 0.0))
    assert list(zip(trades["action_date"], trades["leg"], trades["ts_code"])) == [
        (START, "A", ACE_CODE), (NEXT, "L", L_CODE),
    ]


def test_replay_l_retains_capital_until_after_exit_date():
    _equity, trades = _simulate(l_picks={START: [L_CODE], NEXT: [OTHER]})
    assert list(zip(trades["action_date"], trades["ts_code"])) == [(START, L_CODE)]


def _shadow(dates, *, nav=None, a_plans=None):
    return {"nav": pd.Series(nav if nav is not None else [100_000.0] * len(dates), index=dates),
            "action_dates": dates, "execution": {"initial_cash": 100_000.0},
            "legs": {"A": pd.DataFrame() if a_plans is None else a_plans, "C": pd.DataFrame()}}


def test_alignment_refuses_a_window_before_the_framework_date():
    # E 2026-12-18 删除后不再保留新框架之前的旧口径（旧E计划、旧停手参照、旧M排序）。
    shadow = _shadow(["20261125", START])
    with pytest.raises(ValueError, match="早于ACE\\+M\\+L生效日"):
        run_alignment(shadow, _live(), ma_window=60, lag=6, start="20261125", end=START, ace_m_l_start=START)
    with pytest.raises(ValueError, match="ac_start_date"):
        run_alignment(shadow, _live(), ma_window=60, lag=6, start="20261125", end=START, ace_m_l_start=START,
                      ac_start="20261124")


@pytest.mark.parametrize("ac_start,expected", [("", [f"alignment:m_order:{START}:{L_CODE}"]), (NEXT, [])])
def test_alignment_starts_at_ac_start_and_uses_the_current_m_sort(ac_start, expected):
    dates = [START, NEXT, AFTER]
    live = _live(_buy(START, L_CODE, "M", status="已平仓", exit_date=NEXT), _buy(AFTER, OTHER, "M"))
    references = []

    class Reference:
        def __init__(self, _raw, *, sort_by):
            self.sort_by = sort_by
            references.append(self)

        def __call__(self, _day):
            return {"status": "OK", "candidates": [{**_first(code), "name": "M候选"} for code in (OTHER, L_CODE)]}

    with patch("src.live_alignment.MReference", Reference), \
            patch("src.live_alignment.gated_replay", return_value=_replay()):
        triggers = run_alignment(_shadow(dates), live, ma_window=60, lag=6, start=START, end=AFTER,
                                 ace_m_start="20261113", ace_m_l_start=START, raw_dir="unused",
                                 m_sort_by="ret5", ac_start=ac_start)
    assert [t.key for t in triggers] == expected
    assert [reference.sort_by for reference in references] == ["ret5"]


def test_alignment_uses_official_stop_flags_and_a_c_plan_codes():
    dates = ["20261119", "20261120", "20261123", "20261124", "20261125", START, NEXT]
    plans = pd.DataFrame({"action_date": [dates[2], START], "ts_code": [L_CODE, OTHER]})
    shadow = _shadow(dates, nav=[1, 1, 2, 1, 2, 1, 2], a_plans=plans)
    with patch("src.live_alignment.gated_replay", return_value=_replay()) as replay, \
            patch("src.live_alignment.alignment_triggers", return_value=[]) as check:
        run_alignment(shadow, _live(), ma_window=2, lag=0, start=START, end=NEXT,
                      ace_m_start=dates[0], ace_m_l_start=START)
    assert replay.call_args.args[0] is shadow
    assert replay.call_args.kwargs == {"ma_window": 2, "lag": 0, "ungated_from": dates[0], "slot_end": None}
    # 净值低于2日均线的日子是停手日（只按正式A/C影子净值，不再拼旧版本）。
    assert check.call_args.kwargs["stop_dates"] == {dates[3], START}
    assert check.call_args.kwargs["start"] == START
    assert check.call_args.kwargs["ace_plan_codes"] == {dates[2]: {L_CODE}, START: {OTHER}}


def test_ace_m_framework_path_keeps_the_original_call():
    shadow = _shadow(["20261125", START])
    with patch("src.live_alignment.gated_replay", return_value=_replay()) as replay, \
            patch("src.live_alignment.alignment_triggers", return_value=[]) as check, \
            patch("src.live_alignment.MReference") as reference:
        run_alignment(shadow, _live(), ma_window=60, lag=6, start="20261125", end=START,
                      ace_m_start="20261113", raw_dir="unused")
    assert replay.call_args.args[0] is shadow
    called = dict(replay.call_args.kwargs)
    assert callable(called.pop("slot_end"))   # 有日线才能判断停牌旧仓
    assert called == {"ma_window": 60, "lag": 6, "ungated_from": "20261113"}
    reference.assert_called_once_with("unused", sort_by="amount")
    assert check.call_args.kwargs["ace_m_l_start"] == ""


def _cash_plan(day, code, exit_day):
    return {"signal_date": START, "buy_date": day,
            "action_date": day, "ts_code": code, "status": "OK", "entry_filled": True,
            "position_opened": True, "outcome_observable": True, "entry_price": 10.0,
            "entry_reference_price": 10.0, "exit_price": 10.0, "exit_reference_price": 10.0,
            "stock_return_before_fees": 0.0, "exit_date": exit_day, "position_open_until": exit_day,
            "position_scale": 1.0}


@pytest.mark.parametrize("old_leg,status,blocked", [
    ("E", "已平仓", "exit_day"), ("E", "持仓中", "all"), ("D", "平仓中", "all"),
    ("A", "已平仓", ""), ("M", "已平仓", ""), ("L", "已平仓", ""), ("E", None, ""),
])
def test_retired_leg_position_blocks_new_a_c_like_the_live_engine(old_leg, status, blocked):
    """E（及D）删除后回放里没有这些腿；实盘开盘时还拿着它们的旧仓，ACE不开新仓，回放也要一样。

    只认退役腿；在役腿的占用由回放自己算。汇总表没有平仓状态时不认（不能确定就不改回放）。
    """
    day4 = "20261201"
    dates = [START, NEXT, AFTER, day4]
    plans = pd.DataFrame([_cash_plan(NEXT, OTHER, AFTER), _cash_plan(AFTER, ACE_CODE, day4)])
    live = _live(_buy(START, L_CODE, old_leg, status=status or "", exit_date=NEXT))
    if status is None:
        live = live.drop(columns="execution_status")
    options = dict(ma_window=60, lag=6, start=START, end=day4, ace_m_start="20261113", ace_m_l_start=START,
                   ac_start=NEXT)
    # 实盘这段一笔没买：回放里应开而没开的就是漏单，退役腿旧仓占着的日子不该报。
    triggers = run_alignment(_shadow(dates, a_plans=plans), live, **options)
    expected = {"exit_day": [(AFTER, ACE_CODE)], "all": [], "": [(NEXT, OTHER)]}[blocked]
    assert [t.key for t in triggers] == [f"alignment:missing:{day}:{code}" for day, code in expected]
    with patch("src.live_alignment.alignment_triggers", return_value=[]) as check:
        run_alignment(_shadow(dates, a_plans=plans), live, **options)
    # M、L的同票回避仍按原计划（旧仓占着时L漏单检查另有处理），不跟着改。
    assert check.call_args.kwargs["ace_plan_codes"] == {NEXT: {OTHER}, AFTER: {ACE_CODE}}


def test_shadow_builds_only_a_and_c_from_one_context_and_cache(tmp_path):
    dates = ["20261125", START]
    calendar = tmp_path / "calendar.csv"
    pd.DataFrame({"cal_date": ["20261124"] + dates, "is_open": 1}).to_csv(calendar, index=False)
    calls = []

    def plan(variant, **kwargs):
        calls.append((variant, kwargs["outcome_cache"]))
        return pd.DataFrame({"action_date": [dates[0]], "ts_code": [L_CODE], "variant": [variant]})

    def cash(legs, **kwargs):
        assert set(legs) == {"A", "C"} and kwargs["priority"] == ("A", "C")
        return pd.DataFrame({"action_date": dates, "equity_after": [120_000.0, 120_000.0]})

    with ExitStack() as stack:
        stack.enter_context(patch("src.acde_plan.load_monthly_config", return_value={
            "market_controller": {"minimum_limit_up_count": 50}}))
        context = stack.enter_context(patch("src.acde_plan.plan_context", return_value={
            "signal_pool": "shared_pool", "allowed_actions": set(dates),
            "action_dates": dates}))
        stack.enter_context(patch("src.acde_plan.variant_sets", return_value=({"A": "a", "C": "c"}, {})))
        stack.enter_context(patch("src.acde_plan.execution_kwargs", return_value={"initial_cash": 100_000.0}))
        stack.enter_context(patch("src.acde_plan.build_variant_plan", side_effect=plan))
        stack.enter_context(patch("src.acde_rolling_framework.replay_action_date_cash_portfolio", side_effect=cash))
        result = build_shadow_replay(project_root=tmp_path, feature_path=tmp_path / "features.csv",
                                     sentiment_path=tmp_path / "sentiment.csv", calendar_path=calendar,
                                     start=dates[0], end=START, work_dir=tmp_path / "work")
    assert set(result) == {"nav", "legs", "action_dates", "execution", "detail"}
    assert result["nav"].tolist() == [1.2, 1.2]
    assert context.call_count == 1
    assert [variant for variant, _cache in calls] == ["a", "c"]
    assert len({id(cache) for _variant, cache in calls}) == 1
