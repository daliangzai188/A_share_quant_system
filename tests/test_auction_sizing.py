"""锁定五年竞价方案的定量、限价和申报单位，不连接券商。"""
import pytest

from src.daemon.buy_l import _l_buy_quantity
from src.daemon.buy_m import _m_buy_quantity
from src.daemon.common import _ac_auction_order, _ml_auction_order


def ac(**overrides):
    args = dict(upper_limit=12, pre_close=10, target_qty=1_300, auction_cash=11_309.99,
                reference_price=10, signal_day_amount=20_000_000, live_cfg={"pov_auction_share": 0.001})
    return _ac_auction_order(**{**args, **overrides})


def ml(quantity_fn, code, upper, budget, *, cash=None, pre_close=10, **cfg):
    return _ml_auction_order(ts_code=code, upper_limit=upper, pre_close=pre_close, budget=budget,
                             auction_cash=budget if cash is None else cash, quantity_fn=quantity_fn, live_cfg=cfg)


def test_ac_size_before_lifting_price_and_floor_to_cents():
    # 11.20 定量得 1000 股，11.30999 必须向下取分。直接按涨停价定量只得 900 股。
    assert ac() == (11.30, 1_000, 1_000, 20_000, 0.001)
    assert ac(target_qty=800)[:3] == (12, 800, 800)
    assert ac(upper_limit=11)[:3] == (11, 1_000, 1_000)
    assert ac(auction_cash=1_119.99)[:3] == (11.20, 0, 0)


def test_ac_capacity_uses_signal_reference_not_ex_rights_price():
    # 昨收 10 元用于竞价定量，信号日收盘 10.10 元用于容量，4000 元只够 300 股。
    assert ac(reference_price=10.10, signal_day_amount=4_000_000) == (12, 1_000, 300, 4_000, 0.001)
    assert ac(signal_day_amount=0) == (11.20, 1_000, 0, 0, 0)
    assert ac(reference_price=0) == (11.20, 1_000, 0, 0, 0)
    assert ac(signal_day_amount=0, pov_enabled=False) == (11.30, 1_000, 1_000, 0, 0)


@pytest.mark.parametrize("fn,code,prev,upper,budget,cash,expected,opening", [
    (_m_buy_quantity, "300641.SZ", 7.86, 9.43, 131_630.46, 131_630.46, (8.83, 14_900, 14_900), 9.31),
    (_l_buy_quantity, "300562.SZ", 11.90, 14.28, 29_986.85, 25_729.32, (13.54, 1_900, 2_200), 13.99),
    (_m_buy_quantity, "300528.SZ", 17.58, 21.10, 72_300.02, 72_300.02, (20.08, 3_600, 3_600), 20.35),
])
def test_three_historical_openings_above_new_limit(fn, code, prev, upper, budget, cash, expected, opening):
    # 开盘价只用于事后核对。三笔旧限价均覆盖开盘价，新限价均不足。
    order = ml(fn, code, upper, budget, cash=cash, pre_close=prev)
    assert order == expected
    price, shares, _ = order
    assert price < opening < upper - 0.01
    assert shares * price <= min(budget, cash)


def test_ml_lift_can_cover_thirteen_percent_but_never_cross_ceiling_or_budget():
    assert ml(_m_buy_quantity, "300001.SZ", 12, 11_339.99, cash=20_000) == (11.33, 1_000, 1_000)
    assert ml(_l_buy_quantity, "300001.SZ", 12, 1_210) == (11.99, 100, 100)
    assert ml(_l_buy_quantity, "600001.SH", 11, 11_000) == (10.99, 1_000, 1_000)
    assert ml(_l_buy_quantity, "300001.SZ", 12, 11_200, cash=0) == (11.20, 0, 1_000)


@pytest.mark.parametrize("fn,code,upper,budget,expected", [
    # 北交所估价 11.50，260 股减 100。科创板估价 11.00，454 股减 200。
    (_l_buy_quantity, "920001.BJ", 13, 3_000, (12.99, 160, 230)),
    (_l_buy_quantity, "688001.SH", 12, 5_000, (11.99, 254, 417)),
    (_m_buy_quantity, "688001.SH", 12, 5_000, (11.99, 254, 417)),
    # 已够一笔补仓、缩量后不够首单、连首单也不够。
    (_l_buy_quantity, "920001.BJ", 13, 4_320, (12.99, 332, 332)),
    (_l_buy_quantity, "920001.BJ", 13, 1_300, (12.99, 100, 100)),
    (_m_buy_quantity, "688001.SH", 12, 2_397, (11.99, 0, 0)),
])
def test_reserve_only_when_both_orders_can_reach_minimum(fn, code, upper, budget, expected):
    assert ml(fn, code, upper, budget) == expected


def test_reserve_uses_budget_without_exceeding_available_cash():
    assert ml(_l_buy_quantity, "920001.BJ", 13, 3_000, cash=2_500) == (12.99, 192, 230)
    assert ml(_l_buy_quantity, "920001.BJ", 13, 3_000, cash=2_800) == (12.99, 160, 230)


@pytest.mark.parametrize("invalid", [0, -1, float("nan"), float("inf")])
def test_unavailable_pre_close_preserves_legacy_ceiling(invalid):
    assert ac(pre_close=invalid)[:3] == (12, 900, 900)
    assert ml(_m_buy_quantity, "300001.SZ", 12, 11_200, pre_close=invalid) == (11.99, 900, 900)
    assert ml(_l_buy_quantity, "920001.BJ", 13, 3_000, pre_close=invalid) == (12.99, 230, 230)


def test_sizing_parameters_are_applied_and_validated():
    assert ac(live_cfg={"auction_sizing_premium": 0.20})[:3] == (12, 900, 900)
    assert ml(_l_buy_quantity, "920001.BJ", 13, 3_000, auction_reserve_fraction=0) == (12.99, 200, 230)
    with pytest.raises(ValueError, match="竞价定量涨幅"):
        ac(live_cfg={"auction_sizing_premium": -0.01})
    with pytest.raises(ValueError, match="竞价补仓预留比例"):
        ml(_l_buy_quantity, "920001.BJ", 13, 3_000, auction_reserve_fraction=1.01)
