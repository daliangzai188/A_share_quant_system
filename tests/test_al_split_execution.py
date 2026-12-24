"""临时正式计划文件 + 模拟券商，验收 A 定仓与 L 竞价、开盘重算共用一份分仓。"""
from __future__ import annotations

import datetime
import json
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from src import strategy_l
from src.portfolio_ace_m import CL_REFERENCE_VERSION
from src.daemon import buy, buy_l, jobs, plans, qmt, state
from src.rolling_signal_store import save_recent_signal
from tests.daemon_testing import patch_daemon
from tests.test_l_sizing_beside_ace import AccountAdapter


DAY, PREV = "20260921", "20260918"
A, L, M = "300977.SZ", "300100.SZ", "300200.SZ"
ASSET = 200_000.0


class Session:
    """在同一账户快照里走真实计划校验、资金预留和股数计算，委托只进入内存。"""

    def __init__(self, root):
        self.orders_path = root / "orders.csv"
        self.signal_path = root / "signals.json"
        self.config = {"portfolio_framework": "ace_m_l", "trade_mode": "live", "qmt_enabled": True,
                       "broker_adapter_enabled": True, "live_trade": {"cash_buffer_amount": 1000}}
        self.mode, self.streak = "FULL", 1.0
        self.local, self.broker = [], []
        quote = SimpleNamespace(open_price=0.0, last_price=0.0, upper_limit=12.0, pre_close=10.0, suspended=False)
        self.adapter = AccountAdapter({L: quote, A: quote}, total_asset=ASSET, available_cash=ASSET, market_value=0.0)
        self.adapter.query_positions = lambda: self.broker
        self.plan()
        self.signal()

    def plan(self, *, leg="A", copies=1, **changes):
        order = dict(ts_code=A, strategy_leg=leg, side="BUY", planned_action="PLAN_BUY_T1_OPEN",
                     planned_order_date=DAY, signal_date=PREV, reference_price=10.0, round_lot_shares=100)
        order.update(changes)
        pd.DataFrame([order] * copies).to_csv(self.orders_path, index=False)
        self.decisions = pd.DataFrame([dict(order, action="ALLOW_ABC_BUY_PREVIEW")])

    def confirm_normal_c(self, monkeypatch):
        """本组验证分仓，给正式 C 单配上同日同票正常核验结果，仍走真实凭据校验。"""
        from src import c_risk
        root = self.orders_path.parent
        monkeypatch.setattr(c_risk, "_bj_stamp", lambda: DAY + "092000")
        monkeypatch.setattr(c_risk, "get_project_root", lambda: root)
        self.config["c_risk_enabled"] = True
        row = pd.read_csv(self.orders_path, dtype=str).iloc[0].to_dict()
        c_risk.save_request(root, row, row["signal_date"], self.config)
        req = c_risk.request_for(row, DAY)
        result = dict(req, stage="PREOPEN", observed=DAY+"083300", decision="NORMAL", reason="模拟公告核验通过")
        ref = root / c_risk.REFERENCE_PATH
        ref.parent.mkdir(parents=True, exist_ok=True)
        ref.write_text(json.dumps(dict(signal_date=row["signal_date"], c_risk=result)), encoding="utf-8")
        assert c_risk.c_risk_for_order(row, DAY, self.config) == "NORMAL"

    def signal(self, **changes):
        signal = dict(ts_code=L, strategy_leg="L", name="模拟标的", planned_buy_date=DAY, signal_date=PREV,
                      status="SIGNAL_READY", l_version=strategy_l.L_VERSION, l_allowed=True)
        signal.update(changes)
        save_recent_signal(self.signal_path, signal, strategy_leg="L")

    def hold(self, leg, code, value, day):
        self.local.append(dict(status="open", strategy_leg=leg, ts_code=code, buy_date=day,
                               shares=int(value / 10), buy_price=10.0))
        self.broker.append(SimpleNamespace(ts_code=code, volume=int(value / 10), market_value=value))
        self.adapter.account["market_value"] += value
        self.adapter.account["available_cash"] -= value

    def resize(self):
        action = plans._combined_open_action_for_current_mode(self.decisions)
        selected = plans._select_unique_buy_order_for_action(
            pd.read_csv(self.orders_path, dtype={"ts_code": str}), action, context="模拟开仓")
        assert len(selected) == 1
        return buy.resize_buy_orders_for_live_account(
            selected, self.adapter.query_account(), {}, current_market_value=0.0,
            m_market_value=qmt._non_ace_market_value(self.broker), broker_positions=self.broker,
            action_date=DAY, log_adjust=False,
        ).iloc[0]

    def opening_budget(self):
        ctx = buy_l._l_context(DAY, self.broker, ASSET, self.streak)
        return buy_l._l_budget(self.config, self.adapter.query_account(), ctx,
                               buy_l._l_signal_for_today(DAY), DAY, self.streak)


@pytest.fixture
def session(tmp_path):
    s = Session(tmp_path)
    now = datetime.datetime(2026, 9, 21, 9, 20, 17)
    with ExitStack() as stack:
        stack.enter_context(patch("src.live_order_gateway.LiveOrderGateway", autospec=True))
        for name, replacement in {
            "L_SIGNAL_RECENT_PATH": s.signal_path, "L_EXEC_STATE_PATH": tmp_path / "l_state.json",
            "PENDING_BUY_FILE": tmp_path / "pending.json", "POV_STATE_FILE": tmp_path / "pov.json",
            "today_beijing": now.date, "now_beijing": lambda: now,
            "_load_calendar": lambda: ({PREV, DAY}, DAY), "load_json_config": lambda path: s.config,
            "read_cached_combined_decisions": lambda: (s.decisions, s.orders_path),
            "_signal_day_amount": lambda code, day: 1e9, "_ace_gate_mode_for": lambda day: s.mode,
            "loss_streak_multiplier_for": lambda day, cfg: s.streak, "load_positions": lambda: s.local,
            "_qmt_get": lambda cfg: s.adapter, "_start_pov_worker": lambda: None,
            "_l_exit_date": lambda day: "20260922", "_exit_account_fingerprint": lambda: "test",
            "_trade_intent_store": lambda: SimpleNamespace(list_active_intents=lambda **kw: []),
            "check_and_close_positions": lambda: None, "_start_premarket_buy_monitor": lambda: None,
            "_track_execution": lambda *a, **kw: None, "_notify": lambda *a, **kw: None,
        }.items():
            stack.enter_context(patch_daemon(name, replacement))
        yield s


@pytest.mark.parametrize("mode,allowed,a_pct,l_pct", [
    ("FULL", True, .398, .597), ("FULL", False, .398, .25),
    ("REDUCED", True, .20, .60), ("REDUCED", False, .20, .25),
])
@pytest.mark.parametrize("mult", [1.0, .3])
def test_a_resize_l_auction_and_opening_agree(session, mode, allowed, a_pct, l_pct, mult):
    session.mode, session.streak = mode, mult
    session.signal(l_allowed=allowed)
    jobs.job_premarket_buy()
    [pending] = state.load_pending_buys()
    [pov] = state._pov_load_state()["items"]
    assert pending["entry_target_amount"] == pytest.approx(ASSET * a_pct * mult)
    assert pending["entry_min_acceptable_amount"] == pytest.approx(ASSET * a_pct * mult * .80 / .825)
    assert pov["target_actual_amount"] == pytest.approx(pending["entry_target_amount"])
    assert pov["hard_cap_amount"] == pytest.approx(pending["entry_hard_cap_amount"])
    buy_l.job_l_premarket_buy()
    ace_order, l_order = session.adapter.orders
    assert (ace_order.strategy_leg, l_order.strategy_leg) == ("A", "L")
    assert ace_order.quantity * ace_order.price <= pov["hard_cap_amount"] + .01
    item = buy_l._l_load_state()["items"][0]
    assert item["target_amount"] == pytest.approx(ASSET * l_pct * mult)
    assert item["target_amount"] == pytest.approx(session.opening_budget()["amount"])
    assert item["target_amount"] + pov["hard_cap_amount"] <= ASSET * .995 + .01
    # 昨收10元，先按11.20元定整手，再把限价抬到预算可承受的最高分，至多11.99元。
    budget_cents = round(ASSET * l_pct * mult * 100)
    shares = budget_cents // (1120 * 100) * 100
    assert (l_order.quantity, l_order.price) == (shares, min(1199, budget_cents // shares) / 100)
    assert l_order.quantity * l_order.price <= item["target_amount"] + .01
    assert sum(o.quantity * o.price for o in session.adapter.orders) + 1000 <= ASSET + .01
    buy_l.job_l_premarket_buy()
    assert len(session.adapter.orders) == 2


def test_carried_m_reduces_a_before_l_and_partial_fills_are_not_reserved_twice(session):
    session.hold("M", M, 40_000, PREV)
    assert session.resize().live_target_amount == pytest.approx(39_600)
    assert session.opening_budget()["amount"] == pytest.approx(119_400)
    session.hold("A", A, 20_000, DAY)
    assert session.opening_budget()["amount"] == pytest.approx(119_400)


def test_same_day_l_fill_does_not_revert_to_full_a_or_consume_two_l_budgets(session):
    session.hold("M", M, 40_000, PREV)
    session.hold("L", L, 50_000, DAY)
    assert buy._enqueue_opening_pov_from_plan(
        session.orders_path, open_action="ALLOW_ABC_BUY_PREVIEW", reason="模拟重启")
    [pov] = state._pov_load_state()["items"]
    assert pov["target_actual_amount"] == pytest.approx(39_600)
    assert pov["hard_cap_amount"] == pytest.approx(39_600)


def test_pending_ace_freeze_caps_actual_l_order_and_preserves_target_for_pov(session):
    # 模拟重启时已有一笔高于新目标的未终态委托，不能把券商未更新的可用额当作可花现金。
    state.save_pending_buys([dict(order_id="earlier", strategy_leg="A", ts_code=A, qty=8200, ref_price=10.0)])
    session.adapter.account.update(available_cash=ASSET, frozen_cash=82_000)
    buy_l.job_l_premarket_buy()
    item = buy_l._l_load_state()["items"][0]
    assert item["target_amount"] == pytest.approx(119_400)
    [order] = session.adapter.orders
    # 可冻结117,000元，按11.20元取整后只挂10,400股，抬至11.25元正好用满。
    assert (order.quantity, order.price) == (10400, 11.25)
    assert order.quantity * order.price + 82_000 + 1000 <= ASSET
    assert item["auction_cash_limited"]


@pytest.mark.parametrize("changes", [
    {"signal_date": "20260917"}, {"l_version": "expired"}, {"status": "NO_SIGNAL"},
    {"planned_buy_date": "20260922"}, {"ts_code": "300977"}, {"l_allowed": "False"},
])
def test_ineligible_l_never_splits_a(session, changes):
    session.signal_path.unlink()
    session.signal(**changes)
    assert session.resize().live_target_amount == pytest.approx(140_000)
    buy_l.job_l_premarket_buy()
    assert not session.adapter.orders


def test_previous_l_position_still_occupies_cash_without_a_new_split(session):
    session.hold("L", M, 80_000, PREV)
    assert session.resize().live_target_amount == pytest.approx(119_000)   # 19.9 万 − 旧 L 8 万
    buy_l.job_l_premarket_buy()
    assert not session.adapter.orders


@pytest.mark.parametrize("leg", ["C"])  # E 于2026-12-18删除
def test_c_short_history_preserves_existing_targets(session, leg, monkeypatch):
    if leg == "C":
        session.signal(cl_reference=dict(version=CL_REFERENCE_VERSION, signal_date=PREV, planned_buy_date=DAY,
                                         C_count=0, C=[], L_count=0, L=[], preference=""))
    session.plan(leg=leg)
    if leg == "C":
        session.confirm_normal_c(monkeypatch)
    assert session.resize().live_target_amount == pytest.approx(140_000)
    assert session.opening_budget()["amount"] == pytest.approx(50_000)   # 留足 ACE 14 万后 L 仍够 25%


@pytest.mark.parametrize("changes", [
    {"copies": 2}, {"planned_order_date": PREV}, {"planned_action": "CANCEL"}, {"signal_date": "20260917"},
])
def test_ambiguous_or_stale_orders_never_promote_l(session, changes):
    session.plan(**changes)
    assert session.opening_budget()["pct"] <= .25


def test_disabled_l_preserves_a_target(session):
    session.config["strategy_l"] = {"enabled": False}
    assert session.resize().live_target_amount == pytest.approx(140_000)
    buy_l.job_l_premarket_buy()
    assert not session.adapter.orders


def test_old_m_on_same_symbol_blocks_l_without_reducing_a_target(session):
    session.hold("M", L, 20_000, PREV)
    assert session.resize().live_target_amount == pytest.approx(140_000)
    buy_l.job_l_premarket_buy()
    assert not session.adapter.orders


@pytest.mark.parametrize("old_leg,plan_leg", [("C", "A"), ("E", "C"), ("A", "C")])  # E 旧仓仍算ACE持仓
def test_old_ace_blocks_splitting_without_reserving_an_unexecutable_plan(session, old_leg, plan_leg):
    session.hold(old_leg, M, 40_000, PREV)
    session.plan(leg=plan_leg)
    budget = session.opening_budget()
    assert budget["pct"] == pytest.approx(.25)
    assert budget["amount"] == pytest.approx(50_000)
    assert budget["by_total_cap"] == pytest.approx(159_000)
    buy_l.job_l_premarket_buy()
    [order] = session.adapter.orders
    assert order.strategy_leg == "L"
    assert (order.quantity, order.price) == (4400, 11.36)
    assert order.quantity * order.price <= budget["amount"]
    [item] = state._l_load_state()["items"]
    assert item["target_amount"] == pytest.approx(budget["amount"])


@pytest.mark.parametrize("mode,mult,expected", [
    ("FULL", 1., 44_000), ("REDUCED", 1., 44_000), ("FULL", .3, 15_000), ("REDUCED", .3, 36_000),
])
def test_old_ace_and_m_still_occupy_cash_until_sold(session, mode, mult, expected):
    session.mode, session.streak = mode, mult
    session.hold("C", "300600.SZ", 40_000, PREV)
    session.local[0]["status"] = "sell_pending"
    session.hold("M", M, 115_000, PREV)
    budget = session.opening_budget()
    assert budget["by_total_cap"] == pytest.approx(44_000)
    assert budget["amount"] == pytest.approx(expected)


def test_old_ace_still_blocks_l_on_the_same_stock(session):
    session.hold("C", L, 40_000, PREV)
    buy_l.job_l_premarket_buy()
    assert not session.adapter.orders


@pytest.mark.parametrize("leg", ["C"])  # E 于2026-12-18删除
def test_same_day_partial_ace_fill_keeps_remaining_reserve_once(session, leg):
    # 旧 M 占 2 万，ACE 4 万已成交、14 万目标尚余 10 万。L 最多使用 19.9 - 2 - 4 - 10 = 3.9 万。
    if leg == "C":
        session.signal(cl_reference=dict(version=CL_REFERENCE_VERSION, signal_date=PREV, planned_buy_date=DAY,
                                         C_count=0, C=[], L_count=0, L=[], preference=""))
    session.plan(leg=leg)
    session.hold("M", M, 20_000, PREV)
    session.hold(leg, A, 40_000, DAY)
    assert session.opening_budget()["amount"] == pytest.approx(39_000)


@pytest.mark.parametrize("evidence", [
    "pending", "pending_unknown", "missing_date", "locked_pov", "c_pov", "today_fill", "submitting", "intent",
])
def test_old_ace_never_frees_an_outstanding_ace_commitment(session, evidence):
    # 模拟恢复时旧仓与当日真实买入证据并存，不能只根据旧仓取消缓存计划的预留（6 万 + 14 万 > 19.9 万）。
    session.hold("C", M, 60_000, PREV)
    with ExitStack() as stack:
        if evidence == "pending":
            state.save_pending_buys([dict(order_id="pending-a", strategy_leg="A", ts_code=A,
                                          qty=12000, ref_price=10.0)])
        elif evidence == "pending_unknown":
            stack.enter_context(patch_daemon("load_pending_buys", side_effect=OSError("无法读取待买")))
        elif evidence == "missing_date":
            session.local[0].pop("buy_date")
        elif evidence == "c_pov":
            session.plan(leg="C")
            state._pov_save_state({"date": DAY, "items": [dict(strategy_leg="C", ts_code=A, done=False)]})
        elif evidence == "locked_pov":
            lock = dict(day=DAY, a_code=A, l_code="", target=140_000., hard=140_000., allowed=False)
            state._pov_save_state({"date": DAY, "items": [dict(strategy_leg="A", ts_code=A,
                                                               al_allocation=lock)]})
        elif evidence == "today_fill":
            session.hold("A", A, 10_000, DAY)
        elif evidence == "submitting":
            request = SimpleNamespace(business_date=DAY, quantity=12000, price=10.)
            stack.enter_context(buy_l._reserve_ace_auction_for_l(request))
        else:
            intent = dict(business_date=DAY, strategy_leg="A", ts_code=A, target_qty=12000,
                          filled_qty=0, limit_price=10.)
            store = SimpleNamespace(list_active_intents=lambda **kw: [intent])
            stack.enter_context(patch_daemon("_trade_intent_store", lambda: store))
        assert session.opening_budget()["amount"] == pytest.approx(0)
        buy_l.job_l_premarket_buy()
        assert not session.adapter.orders


def test_old_ace_ignores_finished_pov_and_unrelated_intents(session):
    session.hold("C", M, 40_000, PREV)
    state._pov_save_state({"date": DAY, "items": [dict(strategy_leg="C", ts_code=A, done=True)]})
    rows = [dict(business_date=PREV, strategy_leg="A"), dict(business_date=DAY, strategy_leg="M")]
    store = SimpleNamespace(list_active_intents=lambda **kw: rows)
    with patch_daemon("_trade_intent_store", lambda: store):
        assert session.opening_budget()["amount"] == pytest.approx(50_000)


def test_existing_m_can_exhaust_a_and_still_caps_l(session):
    session.hold("M", M, 144_000, PREV)
    assert session.resize().live_target_amount == pytest.approx(0)
    assert session.opening_budget()["amount"] == pytest.approx(55_000)


@pytest.mark.parametrize("surviving_state", ["pending", "pov"])
def test_l_signal_arrives_after_standalone_a_has_committed(session, surviving_state):
    # 09:20 两次读计划之间信号才到，不能同时保留 70% A 和 59.7% L。
    session.signal_path.unlink()
    jobs.job_premarket_buy()
    [pending] = state.load_pending_buys()
    assert pending["entry_target_amount"] == pytest.approx(140_000)
    if surviving_state == "pending":
        state._pov_save_state({"date": DAY, "items": []})
    else:
        state.clear_pending_buys()
    session.signal()
    buy_l.job_l_premarket_buy()
    [item] = state._l_load_state()["items"]
    assert item["target_amount"] + pending["entry_target_amount"] <= ASSET * .995 + .01
    assert session.opening_budget()["amount"] <= 50_000.01


@pytest.mark.parametrize("changed", [False, True])
def test_requeued_a_cannot_expand_after_l_signal_disappears_or_changes(session, changed):
    jobs.job_premarket_buy()
    [before] = state._pov_load_state()["items"]
    assert before["target_actual_amount"] == pytest.approx(79_600)
    state.clear_pending_buys()
    session.signal_path.unlink()
    if changed:
        session.signal(ts_code=A)
    buy._enqueue_opening_pov_from_plan(
        session.orders_path, open_action="ALLOW_ABC_BUY_PREVIEW", reason="同日重复恢复")
    [after] = state._pov_load_state()["items"]
    assert after["target_actual_amount"] == pytest.approx(before["target_actual_amount"])
    assert after["hard_cap_amount"] == pytest.approx(before["hard_cap_amount"])


def test_a_recovery_observes_l_commitment_even_if_signal_file_was_lost(session):
    # A 竞价没挂出，L 已按双计划定仓，模拟竞价部分成交后信号文件不可用。
    buy_l.job_l_premarket_buy()
    saved = state._l_load_state()
    [item] = saved["items"]
    assert item["target_amount"] == pytest.approx(119_400)
    session.hold("L", L, 50_000, DAY)
    item.update(stage="pov", auction_filled_qty=5000, auction_cost=50_000)
    state._l_save_state(saved)
    session.signal_path.unlink()
    assert buy._enqueue_opening_pov_from_plan(
        session.orders_path, open_action="ALLOW_ABC_BUY_PREVIEW", reason="A竞价未挂出")
    [pov] = state._pov_load_state()["items"]
    assert pov["target_actual_amount"] == pytest.approx(79_600)
    assert pov["hard_cap_amount"] + item["target_amount"] <= ASSET * .995 + .01


def test_l_signal_arrives_while_standalone_a_awaits_broker_ack(session):
    # A 等待券商回执时调度器可能先放行 L，此时 pending 与 POV 都还没有落盘。
    session.signal_path.unlink()
    submit = session.adapter.place_order

    def delayed_ack(request):
        if request.strategy_leg == "A":
            session.signal()
            buy_l.job_l_premarket_buy()
        return submit(request)

    session.adapter.place_order = delayed_ack
    jobs.job_premarket_buy()
    [pending] = state.load_pending_buys()
    [item] = state._l_load_state()["items"]
    assert pending["entry_target_amount"] == pytest.approx(140_000)
    assert item["target_amount"] + pending["entry_target_amount"] <= ASSET * .995 + .01
    assert sum(o.quantity * o.price for o in session.adapter.orders) <= ASSET - 1000


def test_l_recovery_after_ace_plan_refresh_counts_a_fill_once(session):
    jobs.job_premarket_buy()
    state.clear_pending_buys()
    session.hold("A", A, 60_000, DAY)
    session.decisions = pd.DataFrame([{"action": "HOLD"}])
    assert session.opening_budget()["amount"] == pytest.approx(119_400)


def test_standalone_l_bought_before_a_plan_limits_late_a_recovery(session):
    session.decisions = pd.DataFrame([{"action": "HOLD"}])
    buy_l.job_l_premarket_buy()
    [item] = state._l_load_state()["items"]
    assert item["target_amount"] == pytest.approx(50_000)
    session.hold("L", L, 10_000, DAY)
    session.signal_path.unlink()
    session.plan()
    row = session.resize()
    assert row.live_target_amount == pytest.approx(140_000)
    assert row.live_hard_cap_amount + item["target_amount"] <= ASSET * .995 + .01


@pytest.mark.parametrize("asset", [300_000, 1_000_000])
def test_reduced_a_with_carried_m_preserves_targets_and_caps_actual_auction_orders(session, asset):
    # 甲停手仍先给 A 20%，M 旧仓占 20%，L 获剩余 59.5%。可用余额尚未扣 A 竞价冻结。
    session.mode = "REDUCED"
    session.adapter.account.update(total_asset=asset, available_cash=asset)
    carried_m = asset * .20
    session.hold("M", M, carried_m, PREV)
    jobs.job_premarket_buy()
    buy_l.job_l_premarket_buy()
    [pending] = state.load_pending_buys()
    [item] = state._l_load_state()["items"]
    assert pending["entry_target_amount"] == pytest.approx(asset * .20)
    assert item["target_amount"] == pytest.approx(asset * .595)
    a_order, l_order = session.adapter.orders
    assert (a_order.strategy_leg, l_order.strategy_leg) == ("A", "L")
    nominal = a_order.price * a_order.quantity + l_order.price * l_order.quantity
    assert carried_m + nominal <= asset * .995 + .01


def test_l_commitment_prevents_late_a_from_rebuying_the_same_stock(session):
    session.decisions = pd.DataFrame([{"action": "HOLD"}])
    buy_l.job_l_premarket_buy()
    session.plan(ts_code=L)
    assert not buy._enqueue_opening_pov_from_plan(
        session.orders_path, open_action="ALLOW_ABC_BUY_PREVIEW", reason="同票冲突")
    assert not state._pov_load_state().get("items")
