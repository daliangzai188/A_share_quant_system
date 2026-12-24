"""停牌锁住的旧仓不再占名额（2026-12-25）：判断本身、组合回放、实盘定仓与下单、对账、晚间通知与公告审核名单。

实盘部分沿用 A、L 分仓测试的模拟会话：账户总资产 20 万，委托只进内存。
"""
from __future__ import annotations

import json
from unittest.mock import Mock

import pandas as pd
import pytest

from src.ace_m_replay import replay_ace_m, replay_ace_m_l
from src.daemon import buy_l, buy_m, jobs, plan_notice, plans, qmt, state
from src.suspended_holding import DailySuspensions, slot_end, slot_released
from tests.daemon_testing import patch_daemon
from tests.test_al_split_execution import A, ASSET, DAY, L, M, PREV, session  # noqa: F401

STUCK = "300600.SZ"                                                    # 停牌锁住的旧票
BOUGHT, PLANNED = "20260915", "20260916"                               # 计划卖出日早于 DAY


def write_daily(raw, day, *, missing=(), zero=(), rows=1100):
    (raw / "daily").mkdir(parents=True, exist_ok=True)
    codes = ["%06d.SZ" % i for i in range(1, rows)] + [STUCK]
    frame = pd.DataFrame({"ts_code": [c for c in codes if c not in missing]})
    frame["vol"] = [0.0 if c in zero else 100.0 for c in frame.ts_code]
    frame.to_csv(raw / "daily" / (day + ".csv"), index=False)


# ---------- 判断本身 ----------

def test_suspension_is_a_missing_row_in_a_complete_market_file(tmp_path):
    check = DailySuspensions(tmp_path)
    write_daily(tmp_path, "20260916")
    assert not check(STUCK, BOUGHT, "20260917")                        # 有成交
    write_daily(tmp_path, "20260917", missing=[STUCK])
    assert not check(STUCK, BOUGHT, "20260917")                        # 当天停没停牌，当天开盘前还不知道
    assert check(STUCK, BOUGHT, "20260918")
    assert not check(STUCK, "20260917", "20260918")                    # 买入日当天不算
    write_daily(tmp_path, "20260918", zero=[STUCK])
    assert check(STUCK, "20260917", "20260921")                        # 有行但成交量为 0 也是停牌


@pytest.mark.parametrize("problem", ["no_file", "thin", "blank_volume", "broken"])
def test_unreliable_market_file_never_releases(tmp_path, problem):
    path = tmp_path / "daily" / "20260917.csv"
    if problem == "thin":
        write_daily(tmp_path, "20260917", missing=[STUCK], rows=500)
    elif problem == "blank_volume":
        write_daily(tmp_path, "20260917", missing=[STUCK])
        path.write_text(path.read_text().replace("000001.SZ,100.0", "000001.SZ,"))
    elif problem == "broken":
        path.parent.mkdir(parents=True)
        path.write_text("不是日线")
    assert not DailySuspensions(tmp_path)(STUCK, BOUGHT, "20260918")


def test_refreshed_file_is_read_again(tmp_path):
    check = DailySuspensions(tmp_path)
    write_daily(tmp_path, "20260917", missing=[STUCK], rows=500)       # 先只采到一半
    assert not check(STUCK, BOUGHT, "20260918")
    write_daily(tmp_path, "20260917", missing=[STUCK])
    assert check(STUCK, BOUGHT, "20260918")


def position(**changes):
    return dict(dict(ts_code=STUCK, buy_date=BOUGHT, planned_exit_date=PLANNED, status="sell_pending"), **changes)


@pytest.mark.parametrize("changes, day, released", [
    ({}, DAY, True),
    ({"buy_date": "2026-09-15", "planned_exit_date": "20260916.0"}, DAY, True),
    ({}, PLANNED, False),                                              # 计划卖出日当天照旧占名额
    ({}, "20260917", True),
    ({"planned_exit_date": ""}, DAY, False), ({"planned_exit_date": None}, DAY, False),
    ({"buy_date": ""}, DAY, False), ({"planned_exit_date": BOUGHT}, DAY, False),
    ({"planned_exit_date": "99991231"}, DAY, False),
    ({"manual_exit_only": True}, DAY, False), ({"auto_exit_disabled": True}, DAY, False),
    ({}, "", False),
])
def test_only_overdue_positions_with_clear_dates(changes, day, released):
    assert slot_released(position(**changes), day, lambda *a: True) is released
    assert not slot_released(position(**changes), day, None)           # 没有停牌数据
    assert not slot_released(position(**changes), day, lambda *a: False)   # 只是跌停卖不掉


def test_slot_end_for_reconciliation():
    dates = ["20260914", "20260915", "20260916", "20260917", "20260918", "20260921"]
    plan = {"ts_code": STUCK, "action_date": BOUGHT, "hold_offset": 2}   # 买入日后一个交易日卖
    suspended = lambda code, bought, day: day >= "20260918"             # noqa: E731
    assert slot_end(plan, "20260921", dates, suspended) == "20260917"
    assert slot_end(plan, "20260921", dates, lambda *a: False) == "20260921"
    assert slot_end(plan, PLANNED, dates, suspended) == PLANNED         # 按期卖掉的不受影响
    assert slot_end(dict(plan, hold_offset=""), "20260921", dates, suspended) == "20260921"


# ---------- 组合回放 ----------

DAYS = ["202609%02d" % d for d in (14, 15, 16, 17, 18, 21, 22, 23)]


def replay(framework, *, ace=None, m=None, l=None, exits=None, suspended=None, book=None):
    """exits：{代码: 卖出日}，其余按下一交易日卖。价格 10 元、不赚不亏、不收费。"""
    def fill(code, day):
        return (exits or {}).get(code) or DAYS[DAYS.index(day) + 1], 10.0, 0.0

    plans_ = {day: [dict(strategy_leg=leg, ts_code=code, position_opened=True, outcome_observable=True, status="OK",
                         entry_price=10.0, stock_return_before_fees=0.0, hold_offset=2, action_date=day,
                         exit_date=(exits or {}).get(code) or DAYS[DAYS.index(day) + 1])]
              for day, (leg, code) in (ace or {}).items()}
    fees = dict(cash0=1_000_000.0, commission_rate=0.0, minimum_commission=0.0, transfer_rate=0.0,
                stamp_schedule=[{"rate": 0.0}], suspended=suspended)
    if framework == "ACE+M":
        return replay_ace_m(DAYS, plans_, {}, m or {}, fill, **fees)[1]
    return replay_ace_m_l(DAYS, plans_, {}, m or {}, fill, l or {}, fill, {}, reference_out=book, **fees)[1]


def rows(trades):
    return [(r.action_date, r.leg, r.ts_code, round(r.weight, 4)) for r in trades.sort_values(
        ["action_date", "leg"]).itertuples()]


def from_day(day):
    return lambda code, bought, today: code == STUCK and today >= day


@pytest.mark.parametrize("framework", ["ACE+M", "ACE+M+L"])
def test_replay_locked_ace_stock_frees_the_slot_but_keeps_its_money(framework):
    ace = {DAYS[0]: ("A", STUCK), DAYS[1]: ("A", "300001.SZ"), DAYS[3]: ("A", STUCK), DAYS[4]: ("A", A)}
    kw = dict(ace=ace, exits={STUCK: DAYS[7]})
    assert rows(replay(framework, **kw)) == [(DAYS[0], "A", STUCK, .70)]           # 原来：一直等它卖掉
    # 第 2 天是计划卖出日，仍占名额；第 4 天首选是锁住的同一只，不重买；第 5 天只能用剩下的 99.5% − 70%
    assert rows(replay(framework, suspended=from_day(DAYS[2]), **kw)) == [
        (DAYS[0], "A", STUCK, .70), (DAYS[4], "A", A, .295)]


@pytest.mark.parametrize("framework, weight", [("ACE+M", .175), ("ACE+M+L", None)])
def test_replay_m_is_no_longer_held_back_by_a_locked_ace_stock(framework, weight):
    kw = dict(ace={DAYS[0]: ("A", STUCK)}, m={DAYS[3]: [STUCK, M]}, exits={STUCK: DAYS[7]})
    before = [(DAYS[0], "A", STUCK, .70)] + ([(DAYS[3], "M", M, weight)] if weight else [])
    assert rows(replay(framework, **kw)) == before
    assert rows(replay(framework, suspended=from_day(DAYS[2]), **kw)) == [
        (DAYS[0], "A", STUCK, .70), (DAYS[3], "M", M, .295)]


def test_replay_locked_l_and_m_free_their_own_slots():
    l_case = dict(l={DAYS[0]: [STUCK], DAYS[3]: [L], DAYS[5]: [STUCK]}, exits={STUCK: DAYS[7]})
    assert rows(replay("ACE+M+L", **l_case)) == [(DAYS[0], "L", STUCK, .25)]
    assert rows(replay("ACE+M+L", suspended=from_day(DAYS[2]), **l_case)) == [
        (DAYS[0], "L", STUCK, .25), (DAYS[3], "L", L, .25)]
    m_case = dict(m={DAYS[0]: [STUCK], DAYS[3]: [STUCK, M]}, exits={STUCK: DAYS[7]})
    for framework in ("ACE+M", "ACE+M+L"):
        assert rows(replay(framework, **m_case)) == [(DAYS[0], "M", STUCK, .70)]
        assert rows(replay(framework, suspended=from_day(DAYS[2]), **m_case)) == [
            (DAYS[0], "M", STUCK, .70), (DAYS[3], "M", M, .295)]


def test_replay_total_stays_within_cap_and_reference_book_is_untouched():
    ace = {DAYS[0]: ("C", STUCK), DAYS[3]: ("C", A), DAYS[5]: ("C", "300002.SZ")}
    l = {DAYS[3]: [L], DAYS[5]: ["300003.SZ"]}
    old, new = {}, {}
    replay("ACE+M+L", ace=ace, l=l, exits={STUCK: DAYS[7]}, book=old)
    trades = replay("ACE+M+L", ace=ace, l=l, exits={STUCK: DAYS[7]}, book=new, suspended=from_day(DAYS[2]))
    assert old == new                                                  # C/L 固定基准账本仍按原口径
    today = trades[trades.action_date == DAYS[3]]
    assert today.leg.tolist() == ["C"] and today.weight.tolist() == pytest.approx([.295])   # 先留 ACE，L 没有余额
    assert .70 + today.weight.sum() <= .995 + 1e-9


# ---------- 实盘：定仓与下单 ----------

@pytest.fixture
def locked(session):                                                   # noqa: F811
    """旧票 STUCK 买入 6 万，计划 09-16 卖，停牌没卖掉。"""
    def hold(leg, value=60_000, *, suspended=True):
        session.hold(leg, STUCK, value, BOUGHT)
        session.local[-1].update(planned_exit_date=PLANNED, status="sell_pending")
        stops.return_value = suspended
        return session

    stops = Mock(return_value=True)
    with patch_daemon("_daily_suspensions", lambda raw: stops):
        yield hold


@pytest.mark.parametrize("suspended", [True, False])
def test_live_a_opens_with_what_is_left_and_l_keeps_its_share(locked, suspended):
    s = locked("C", suspended=suspended)
    assert qmt._broker_has_preexisting_strategy_position(s.broker, DAY) is not suspended
    assert qmt._broker_has_preexisting_strategy_position(s.broker, DAY, include_locked=True)
    assert plans.has_open_local_position("ACE", DAY) is not suspended
    assert plans.has_open_local_position()                             # 不分策略的查询仍算有持仓
    jobs.job_premarket_buy()
    if not suspended:
        assert not s.adapter.orders                                    # 没停过牌、只是卖不掉：照旧不开
        return
    [order] = s.adapter.orders
    [item] = state._pov_load_state()["items"]
    # A、L 同日分仓先保 L 的 59.7%，A 只剩 99.5% − 30% − 59.7% = 9.8%（和账户里有旧 M 时同一规则）
    assert order.ts_code == A and item["al_allocation"]["target"] == pytest.approx(ASSET * .098)
    assert order.quantity * order.price <= item["hard_cap_amount"] + .01
    buy_l.job_l_premarket_buy()
    [l_item] = state._l_load_state()["items"]
    assert l_item["target_amount"] == pytest.approx(ASSET * .597)
    assert 60_000 + item["hard_cap_amount"] + l_item["target_amount"] <= ASSET * .995 + .01


def test_live_a_alone_uses_the_remaining_room(locked):
    s = locked("C", 80_000)
    s.signal_path.unlink()
    row = s.resize()
    assert row.live_target_amount == pytest.approx(ASSET * .995 - 80_000)      # 119,000 < 70%
    assert row.live_min_acceptable_amount == pytest.approx(row.live_target_amount * .80 / .825)


@pytest.mark.parametrize("leg", ["C", "L", "M"])
def test_live_same_stock_is_never_bought_again(locked, leg):
    s = locked(leg)
    s.plan(ts_code=STUCK)
    s.signal(ts_code=STUCK)
    s.adapter.quotes[STUCK] = s.adapter.quotes[A]
    jobs.job_premarket_buy()
    buy_l.job_l_premarket_buy()
    assert not s.adapter.orders


@pytest.mark.parametrize("suspended", [True, False])
def test_live_l_slot(locked, suspended):
    s = locked("L", suspended=suspended)
    s.decisions = pd.DataFrame([{"action": "HOLD"}])
    s.mode = "REDUCED"
    buy_l.job_l_premarket_buy()
    if not suspended:
        assert not s.adapter.orders
        return
    [item] = state._l_load_state()["items"]
    assert item["target_amount"] == pytest.approx(ASSET * .60)         # 19.9 万 − 6 万 = 13.9 万 > 60%
    s.hold("M", M, 40_000, PREV)
    assert s.opening_budget()["amount"] == pytest.approx(ASSET * .995 - 100_000)


@pytest.mark.parametrize("leg", ["C", "L", "M"])
def test_live_m_context_counts_locked_money_once(locked, leg):
    s = locked(leg)
    s.signal_path.unlink()
    s.decisions = pd.DataFrame([{"action": "HOLD"}])
    ctx = buy_m._m_ace_context(DAY, s.broker, ASSET, config=s.config)
    assert not ctx["active"] and STUCK in ctx["codes"]
    assert ctx["ace_value"] == 0
    assert ctx["locked_value"] == (0 if leg == "L" else 60_000)        # 锁住的 L 由 L 占用那边扣，不重复
    signal = {"signal_date": PREV, "candidates": [{"ts_code": M, "name": "候选"}]}
    for framework in ("ace_m_l", "ace_m"):
        s.config["portfolio_framework"] = framework
        extras = buy_m._m_framework_extras(s.config, DAY, s.broker, total_asset=ASSET)
        budget = buy_m._m_plan_budget({}, signal, s.config, DAY, dict(ctx, codes=set()), extras,
                                      s.adapter.query_account(), s.broker)
        if framework == "ace_m" and leg == "L":
            continue                                                   # 旧框架不开 L
        assert budget["by_total_cap"] == pytest.approx(ASSET * .995 - 60_000)
        assert budget["amount"] == pytest.approx(139_000)              # 比 70% 的 14 万小，先绑住


def test_live_unclear_suspension_data_keeps_the_slot(session):          # noqa: F811
    session.hold("C", STUCK, 60_000, BOUGHT)
    session.local[-1].update(planned_exit_date=PLANNED)
    with patch_daemon("_daily_suspensions", Mock(side_effect=RuntimeError("读不了"))):
        assert not state._slot_released(session.local[-1], DAY)
        jobs.job_premarket_buy()
    assert not session.adapter.orders


def test_locked_stock_is_still_due_for_sale_every_day(locked):
    s = locked("C")
    assert plans._has_due_close_plan_now()
    held = s.local[-1]
    assert held["planned_exit_date"] == PLANNED                        # 不改计划卖出日
    [marked] = plan_notice._marked_positions(DAY)
    assert marked["slot_released"] and "slot_released" not in held
    assert "停牌锁住、已不占名额" in plan_notice.plan_holding_line([dict(marked, name="旧票")])


# ---------- 播报、晚间通知、公告审核名单 ----------

def test_close_notice_no_longer_says_old_position_blocks(locked, tmp_path):
    from src.open_plan_notification import _held
    s = locked("C")
    marked = plan_notice._marked_positions(DAY)
    assert _held(marked, "ACE") and not _held(marked, "ACE", occupying=True)
    s = locked("L", suspended=False)
    assert _held(plan_notice._marked_positions(DAY), "L", occupying=True)


HEADER = ("strategy_leg,ts_code,name,entry_date,entry_filled_qty,exit_filled_qty,planned_exit_date\n")


@pytest.mark.parametrize("suspended", [True, False])
@pytest.mark.parametrize("held, pick, title", [
    ("L", "301313.SZ", "不开新L（仍有L持仓）"), ("L", STUCK, "不开新L（首选是L的持仓）"),
    ("C", STUCK, "不开新L（首选是ACE（C）的持仓）"),
])
def test_evening_l_push(monkeypatch, tmp_path, held, pick, title, suspended):
    from qmt_native_phase0 import qmt_notify_forwarder as F
    monkeypatch.setattr(F, "ROOT", tmp_path)
    monkeypatch.setattr(F, "EXPORT_DIR", tmp_path)
    monkeypatch.setattr(F, "L_PLAN_PATH", tmp_path / "plan.json")
    for day in ("20261124", "20261125", "20261126", "20261127"):
        write_daily(tmp_path / "data" / "raw", day, missing=[STUCK] if suspended and day > "20261124" else [])
    (tmp_path / "trade_completion_summary.csv").write_text(
        HEADER + f"{held},{STUCK},旧票,20261123,1000,0,20261124\n", encoding="utf-8")
    (tmp_path / "trade_completion_summary.csv.json").write_text('{"received_at": "2026-11-27T16:00:00+08:00"}')
    (tmp_path / "plan.json").write_text(json.dumps({"signals": [dict(
        signal_date="20261127", planned_buy_date="20261130", status="SIGNAL_READY", ts_code=pick, name="首选",
        branch="X", l_allowed=True)]}), encoding="utf-8")
    got, body = F.l_plan_message("20261127", False)
    if held == "L" and pick != STUCK and suspended:
        assert "不开新L" not in got                                     # 名额已放开
    elif held == "L" and pick == STUCK and not suspended:
        assert "仍有L持仓" in got
    else:
        assert title in got and "不买" in body


def test_budget_preview_waits_when_old_stock_is_locked():
    from qmt_native_phase0 import qn_l_notice_budget as budget
    text = budget.l_budget_text({"planned_buy_date": "20261130"}, "20261127", config={}, state_dir=None, log_dir=None,
                                held=[{"leg": "C", "code": STUCK, "locked": True}])
    assert "待盘前核定" in text and "停牌锁住" in text


@pytest.mark.parametrize("suspended", [True, False])
def test_announcement_review_covers_legs_whose_old_stock_is_locked(tmp_path, suspended):
    """旧仓放开名额后，这个策略的候选必须照常审核公告，否则第二天会因为没有许可而买不了。"""
    from qmt_native_phase0 import qn_c_risk_task, qn_candidate_gate as gate, qn_candidate_review as review
    from tests.test_candidate_review import B, CODE, S, STOCK, clock
    from tests.test_eligible_close_review import OTHER, init, pos
    data = init(tmp_path)
    data[gate.POSITIONS] = json.dumps([dict(pos("A", STUCK, day="20251103"), planned_exit_date="20251104")]).encode()
    for day in ("20251104", "20251105", "20251106"):
        write_daily(tmp_path / "data" / "raw", day, missing=[STUCK] if suspended else [])
    read = Mock(return_value=("2025-11-06 15:16:00", data))
    selected, missing = review.roster(tmp_path, tmp_path, S, B, clock(), {}, read)
    request = qn_c_risk_task.request_from_snapshot(tmp_path, read, S, B, clock(), tmp_path)
    assert not missing and bool(request) is suspended
    assert set(selected) == ({STOCK, CODE, OTHER} if suspended else {OTHER})
