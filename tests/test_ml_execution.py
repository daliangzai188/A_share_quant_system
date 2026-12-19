"""M、L 双计划以开盘前可知的信息定仓，竞价与 POV 通过假券商验收。"""
from __future__ import annotations

import datetime
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests import test_ace_m_l_execution as execution
from src.daemon import buy_m
from src.portfolio_ace_m import GATE_REDUCED


DAY = "20260921"
AUCTION = datetime.datetime(2026, 9, 21, 9, 20, 45)
RESULT = datetime.datetime(2026, 9, 21, 9, 26, 10)
POV = datetime.datetime(2026, 9, 21, 9, 30, 10)


@pytest.fixture
def market():
    case = execution.LExecutionTests()
    case.setUp()
    try:
        yield case, case._adapter()
    finally:
        case.tearDown()


def m_item(case):
    return json.loads(case.m_state.read_text(encoding="utf-8"))["items"][0]


def close_l(case):
    state = json.loads(case.l_state.read_text(encoding="utf-8"))
    state["items"][0].update(done=True, finalized=True)
    case.l_state.write_text(json.dumps(state), encoding="utf-8")


def pov_order(case, adapter, **kw):
    for code in adapter.quotes:
        adapter.quotes[code] = case._quote(open_price=10, last=10)
    state = json.loads(case.m_state.read_text(encoding="utf-8"))
    with patch.object(buy_m, "_confirm_fill", return_value=SimpleNamespace(filled_qty=0, is_terminal=True)):
        case._run(lambda: buy_m._m_pov_round(state, {}, case.config, DAY), adapter, now=POV, **kw)
    return state["items"][0]


@pytest.mark.parametrize("streak, target, l_order, m_order, text", [
    (1.0, 44_775, (2200, 11.36), (3900, 11.48), "44.775%"),
    (0.3, 13_432.5, (600, 11.99), (1100, 11.99), "13.4325%"),
])
def test_joint_auction_and_l_release(market, streak, target, l_order, m_order, text):
    case, adapter = market
    case.streak = streak
    case._premarket(adapter)

    def m_auction():
        with patch.object(buy_m, "_notify") as notice:
            buy_m.job_m_premarket_buy()
            return notice.call_args.args[2]

    msg = case._run(m_auction, adapter, now=AUCTION)
    item = m_item(case)
    assert "M与L同日计划" in msg and text in msg
    # 两只昨收均为10元，按11.20元定量后各自在自己的预算内抬价，限价至多11.99元。
    assert [(o.ts_code, o.quantity, o.price) for o in adapter.orders] == [
        ("300100.SZ", *l_order), ("300200.SZ", *m_order)]
    assert l_order[0] * l_order[1] <= 25_000 * streak
    assert m_order[0] * m_order[1] <= target
    assert item["target_amount"] == pytest.approx(target)
    assert item["l_reserved"] == pytest.approx(25_000 * streak)
    close_l(case)
    case.signal = None
    case.streak = 1.0
    adapter.query_account = lambda: SimpleNamespace(total_asset=120_000, available_cash=120_000)
    case._run(lambda: buy_m._m_refresh_target_after_l(item, {}, case.config, DAY), adapter, now=POV)
    assert item["l_reserved"] == 0
    assert item["target_amount"] == pytest.approx(target)


@pytest.mark.parametrize("reject", [False, True])
def test_reselect_or_rejection_preserves_original_cap_after_restart(market, reject):
    case, adapter = market
    # L 竞价未受理，M 仍按双计划执行。M 自己也可能未受理，或竞价零成交需重选。
    with patch.object(execution.buy_l, "_l_submit_buy", return_value=(False, "", "未受理")):
        case._premarket(adapter)
    if reject:
        with patch.object(buy_m, "_m_submit_buy", return_value=(False, "", "未受理")):
            case._run(buy_m.job_m_premarket_buy, adapter, now=AUCTION)
    else:
        case._run(buy_m.job_m_premarket_buy, adapter, now=AUCTION)
        adapter.fills["oid1"] = [SimpleNamespace(filled_qty=0, avg_price=0.0, is_terminal=True)]
    case._run(buy_m.job_m_after_auction, adapter, now=RESULT)
    assert m_item(case)["stage"] == ("pov" if reject else "select")
    close_l(case)
    case.signal = None
    adapter.query_account = lambda: SimpleNamespace(total_asset=110_000, available_cash=110_000)
    item = pov_order(case, adapter)
    assert item["target_amount"] == pytest.approx(44_775)
    # 竞价没成交也走开盘阶梯挂单，第一档=开盘价+2%，股数按这一档价格算（2026-12-18起）
    assert (adapter.orders[-1].ts_code, adapter.orders[-1].quantity) == ("300200.SZ", 4300)
    assert adapter.orders[-1].source_key.endswith("|1|LADDER1")


@pytest.mark.parametrize("source", ["plan", "finalized", "select", "filled"])
def test_missing_m_auction_recovers_from_plan_or_l_state(market, source):
    case, adapter = market
    positions = []
    if source == "select":
        case.l_state.write_text(json.dumps({"date": DAY, "items": [
            {"stage": "select", "signal": case.signal, "done": True, "finalized": True}
        ]}), encoding="utf-8")
        case.signal = None
    elif source != "plan":
        case._premarket(adapter)
        close_l(case)
        case.signal = None
        if source == "filled":
            positions = [dict(strategy_leg="L", ts_code="300100.SZ", buy_date=DAY, status="open")]
            adapter.query_positions = lambda: [SimpleNamespace(ts_code="300100.SZ", market_value=25_000, volume=2500)]
    case._run(buy_m.job_m_after_auction, adapter, now=RESULT, positions=positions)
    item = pov_order(case, adapter, positions=positions)
    assert item["target_amount"] == pytest.approx(44_775)
    # 竞价没成交也走开盘阶梯挂单，第一档=开盘价+2%，股数按这一档价格算（2026-12-18起）
    assert (adapter.orders[-1].ts_code, adapter.orders[-1].quantity) == ("300200.SZ", 4300)
    assert adapter.orders[-1].source_key.endswith("|1|LADDER1")


@pytest.mark.parametrize("scenario, expected", [
    ("no_l", 82_500), ("l_disabled", 82_500), ("l_st", 82_500), ("l_old", 74_500),
    ("l_stop", 74_500), ("ace_stop", 39_500), ("date_mismatch", 74_500),
])
def test_nonjoint_keeps_original_rule(market, scenario, expected):
    case, adapter = market
    positions = []
    if scenario == "no_l":
        case.signal = None
    elif scenario == "l_disabled":
        case.config["strategy_l"] = {"enabled": False}
    elif scenario == "l_st":
        case.signal["name"] = "*ST测试"
    elif scenario == "l_old":
        positions = [dict(strategy_leg="L", ts_code="300100.SZ", buy_date="20260918", status="sell_pending")]
        adapter.query_positions = lambda: [SimpleNamespace(ts_code="300100.SZ", market_value=25_000, volume=2500)]
    else:
        if scenario == "l_stop":
            case.signal["l_allowed"] = False
        elif scenario == "ace_stop":
            case.mode = GATE_REDUCED
        else:
            case.m_signal["signal_date"] = "20260917"
        case._premarket(adapter)
    case._run(buy_m.job_m_premarket_buy, adapter, now=AUCTION, positions=positions)
    item = m_item(case)
    assert not item.get("ml_l_code")
    assert item["target_amount"] == pytest.approx(expected)


def test_same_stock_without_alternative_does_not_order_m(market):
    case, adapter = market
    case.m_signal["candidates"] = case.m_signal["candidates"][:1]
    case._run(buy_m.job_m_premarket_buy, adapter, now=AUCTION)
    assert not adapter.orders
    case._run(buy_m.job_m_after_auction, adapter, now=RESULT)
    assert pov_order(case, adapter)["done"]
    assert not adapter.orders


def test_old_ace_position_blocks_m_even_at_pov_restart(market):
    case, adapter = market
    positions = [dict(strategy_leg="C", ts_code="600010.SH", status="sell_pending", buy_date="20260918")]
    case._run(buy_m.job_m_premarket_buy, adapter, now=AUCTION, positions=positions)
    assert not adapter.orders
    case._run(buy_m.job_m_after_auction, adapter, now=RESULT, positions=positions)
    item = pov_order(case, adapter, positions=positions)
    assert item["done"] and "ACE" in item["done_reason"]
    assert not adapter.orders


def test_auction_partial_fill_only_povs_remaining_amount(market):
    case, adapter = market
    case._premarket(adapter)
    case._run(buy_m.job_m_premarket_buy, adapter, now=AUCTION)
    adapter.fills["oid2"] = [SimpleNamespace(filled_qty=700, avg_price=10.0, is_terminal=True)]
    case._run(buy_m.job_m_after_auction, adapter, now=RESULT)
    close_l(case)
    item = pov_order(case, adapter)
    assert item["auction_cost"] == 7000
    assert item["target_amount"] == pytest.approx(44_775)
    assert adapter.orders[-1].quantity == 3700
    assert item["auction_cost"] + adapter.orders[-1].quantity * adapter.orders[-1].price <= 44_775


def test_l_locked_streak_survives_restart_before_m_order(market):
    case, adapter = market
    case.streak = 0.3
    case._premarket(adapter)
    case.streak = 1.0
    case.signal = None
    case._run(buy_m.job_m_premarket_buy, adapter, now=AUCTION)
    item = m_item(case)
    assert item["target_amount"] == pytest.approx(13_432.5)
    assert item["streak_mult"] == 0.3


def test_cash_still_caps_joint_order_and_release_cannot_exceed_plan(market):
    case, adapter = market
    case._premarket(adapter)
    adapter.query_account = lambda: SimpleNamespace(total_asset=100_000, available_cash=20_000)
    case._run(buy_m.job_m_premarket_buy, adapter, now=AUCTION)
    item = m_item(case)
    # L冻结24,992元，M还需为L保留8元，另留1,000元缓冲，剩余18,992元。
    l_order, m_order = adapter.orders
    assert (l_order.quantity, l_order.price) == (2200, 11.36)
    assert item["target_amount"] == pytest.approx(20_000 - 1000 - (25_000 - 2200 * 11.36))
    assert (m_order.quantity, m_order.price) == (1600, 11.87)
    assert m_order.quantity * m_order.price <= item["target_amount"]
    close_l(case)
    adapter.query_account = lambda: SimpleNamespace(total_asset=100_000, available_cash=100_000)
    case._run(lambda: buy_m._m_refresh_target_after_l(item, {}, case.config, DAY), adapter, now=POV)
    assert item["target_amount"] == pytest.approx(44_775)
