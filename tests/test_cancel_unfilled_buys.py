"""14:40 撤未成交买单（2026-12-23，用户同意）：先按委托账本认单，账本里没有或读不到时按备注认。

以前只看备注：L、M和A/C补仓单的备注不在名单里；QMT重启后委托备注变空、单号换成内部引用号，自家的单也认不出来。
"""
from __future__ import annotations

import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.daemon import jobs
from src.trade_intent_store import TradeIntentSpec, TradeIntentStore

DAY = datetime.date(2026, 12, 24)
BUY, SELL = 23, 24


def order(order_id, remark="", *, side=BUY, status=50, **ids):
    return {"order_id": order_id, "stock_code": "300100.SZ", "order_type": side, "order_status": status,
            "order_remark": remark, **ids}


class Broker:
    def __init__(self, orders):
        self.orders, self.cancelled = orders, []

    def query_orders(self):
        return self.orders

    def cancel_order(self, order_id):
        self.cancelled.append(order_id)
        return True


@pytest.fixture
def run(monkeypatch, tmp_path):
    store = TradeIntentStore(tmp_path / "events.sqlite3")

    def claim(order_id, day="20261224"):
        row = store.create_intent(TradeIntentSpec(
            idempotency_key=order_id + day, account_fingerprint="acct", strategy_leg="L", side="BUY", ts_code="300100.SZ",
            business_date=day, purpose="OPEN", source_key="k" + order_id, target_qty=100, limit_price=10.0))
        for step in ("VALIDATED", "PREPARED", "SUBMITTING", "SUBMITTED"):
            store.transition_intent(row["intent_id"], step, broker_order_id=order_id)

    def go(*orders):
        broker = Broker(list(orders))
        monkeypatch.setattr(jobs, "load_json_config", lambda _p: {"broker_adapter_enabled": True, "qmt_enabled": True})
        monkeypatch.setattr(jobs, "_qmt_get", lambda _cfg: broker)
        monkeypatch.setattr(jobs, "today_beijing", lambda: DAY)
        monkeypatch.setattr(jobs, "_exit_account_fingerprint", lambda: "acct")
        monkeypatch.setattr(jobs, "_notify", Mock(return_value=True))
        jobs.job_cancel_unfilled_buy_orders()
        return broker.cancelled

    monkeypatch.setattr(jobs, "_trade_intent_store", lambda: store)
    return SimpleNamespace(go=go, claim=claim)


def test_every_leg_is_recognised_by_the_ledger_even_without_a_remark(run):
    run.claim("1001")
    run.claim("REF-7")                                        # 账本记的是内部引用号，QMT这次报的是合同号
    assert run.go(order("1001"), order("1002", m_strOrderRef="REF-7"), order("1003")) == ["1001", "1002"]


def test_only_todays_own_buys_that_are_still_open_are_cancelled(run):
    for oid in ("1", "2", "3", "4"):
        run.claim(oid)
    run.claim("9", day="20261223")                            # 券商单号可能跨日重复：只认今天的账本
    assert run.go(order("1", side=SELL), order("2", side=99), order("3", status=56), order("4", status=55),
                  order("9"), order("5", "手动买入"), order("0", "新债申购"), order("")) == ["4"]


@pytest.mark.parametrize("remark", [
    "A_SYSTEM_ABC", "盘前买入-10.00-20261224", "盘前买入补挂-10.00-20261224", "POV实际金额校准-20261224",
    "L竞价开仓-20261224", "L买入POV-20261224", "M竞价开仓-20261224", "M买入POV-20261224",
])
def test_remark_still_works_when_the_ledger_cannot_be_read(run, monkeypatch, remark):
    monkeypatch.setattr(jobs, "_trade_intent_store", Mock(side_effect=OSError("账本读不了")))
    assert run.go(order("7", remark), order("8", "手动"), order("0", remark)) == ["7"]


def test_remarks_in_the_list_match_what_the_order_code_really_sends():
    """备注名单要跟着下单代码走：从源码里取L、M、A/C下单时写的备注。"""
    import inspect
    import re

    from src.daemon import buy, buy_l, buy_m

    names = re.search(r"OWN_BUY_PREFIXES = \((.*?)\)", inspect.getsource(jobs.job_cancel_unfilled_buy_orders), re.S).group(1)
    listed = tuple(re.findall(r'"([^"]+)"', names))
    sent = re.findall(r'remark=f"([^{"]+)', inspect.getsource(buy) + inspect.getsource(jobs))
    sent += [leg + channel for module, leg in ((buy_l, "L"), (buy_m, "M"))
             for channel in re.findall(r'(?<!_)channel="([^"LM][^"]*)"', inspect.getsource(module))]
    assert {"L竞价开仓", "L买入POV", "M竞价开仓", "M买入POV"} <= set(sent)
    assert [text for text in sent if not text.startswith(listed)] == []
