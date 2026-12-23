"""L、M 开盘补仓出错时的处理（2026-12-23，用户同意）。

以前整个补仓线程只有一层兜错：某一片查行情或查委托报错，线程就直接停掉，只写一行日志——剩余买入没了没人知道，
已成交的部分也要等重启才记账。撤单后也只等2秒查一次，撤单回报来得晚会漏记撤单前后的成交。
"""
from __future__ import annotations

import copy
import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import pytest

from src.daemon import buy_l, buy_m, orders
from tests.daemon_testing import patch_daemon

BJ = ZoneInfo("Asia/Shanghai")
DAY = datetime.date(2026, 12, 18)
LEGS = [(buy_l, "l", "L"), (buy_m, "m", "M")]
pytestmark = pytest.mark.parametrize("module, prefix, leg", LEGS)


def at(h, m, s=0):
    return datetime.datetime(2026, 12, 18, h, m, s, tzinfo=BJ)


class Clock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += datetime.timedelta(seconds=max(seconds, 0.0))


class Desk:
    """状态每轮都从“磁盘”重新读（深拷贝），这样才测得出出错那一片的进度有没有真的存下来。"""

    def __init__(self, module, prefix, start, item, round_fn, finalize=None):
        self.clock, self.pushes, self.booked = Clock(start), [], []
        self.disk = {"date": "20261218", "items": [item]}
        self.module, self.prefix, self.round_fn, self.finalize = module, prefix, round_fn, finalize

    def save(self, state):
        self.disk = copy.deepcopy(state)

    def run(self):
        module, prefix = self.module, self.prefix
        patches = [
            patch_daemon("now_beijing", self.clock), patch_daemon("today_beijing", return_value=DAY),
            patch("time.sleep", self.clock.sleep),
            patch_daemon("_notify", lambda *a, **k: self.pushes.append((a, k)) or True),
            patch_daemon("_record_live_buy", lambda **k: self.booked.append(k)),
            patch.object(module, "load_json_config", return_value={"broker": {}, "live_trade": {}}),
            patch.object(module, f"_{prefix}_load_state", side_effect=lambda: copy.deepcopy(self.disk)),
            patch.object(module, f"_{prefix}_save_state", side_effect=self.save),
            patch.object(module, f"_{prefix}_pov_round", side_effect=lambda state, *a: self.round_fn(self, state["items"][0])),
        ]
        if self.finalize is not None:
            patches.append(patch.object(module, f"_{prefix}_pov_finalize", side_effect=self.finalize))
        for p in patches:
            p.start()
        try:
            getattr(module, f"_{prefix}_pov_worker")()
        finally:
            for p in reversed(patches):
                p.stop()
        return self.disk["items"][0]


def new_item():
    return {"stage": "pov", "ts_code": "301210.SZ", "name": "模拟", "target_amount": 100_000.0, "auction_cost": 0.0,
            "cost_amt": 0.0, "filled_qty": 0, "slice_no": 0, "order_ids": [], "pov_order_ids": [], "exit_date": "20261221",
            "signal_date": "20261217", "open_price": 10.0, "budget": {}}


def fill_slice(item, qty=1000, price=10.0):
    item["slice_no"] += 1
    oid = "oid%d" % item["slice_no"]
    item["order_ids"].append(oid)
    item["pov_order_ids"].append(oid)
    item["filled_qty"] += qty
    item["cost_amt"] += qty * price


def test_one_bad_slice_keeps_progress_and_the_next_slice_continues(module, prefix, leg):
    """第一片成交后报错：成交、单号、片数都要存下来，09:40:10 用新的片号接着补，不再重复用同一个来源键。"""
    seen = []

    def round_fn(desk, item):
        seen.append((desk.clock.now.time(), item["slice_no"], item["filled_qty"]))
        if len(seen) == 1:
            fill_slice(item)
            raise RuntimeError("QMT委托查询返回None")
        fill_slice(item)
        item.update(done=True, done_reason="目标金额已买足")

    desk = Desk(module, prefix, at(9, 35, 10), new_item(), round_fn)
    item = desk.run()
    assert seen == [(datetime.time(9, 35, 10), 0, 0), (datetime.time(9, 40, 10), 1, 1000)]
    assert item["pov_order_ids"] == ["oid1", "oid2"] and item["filled_qty"] == 2000 and item["finalized"]
    assert desk.booked[0]["shares"] == 2000 and desk.booked[0]["strategy_leg"] == leg
    # 只坏一片：不单独推送，收口那条里说明
    assert len(desk.pushes) == 1 and desk.pushes[0][0][0] == "buy_result" and "执行出错" in desk.pushes[0][0][2]
    assert item["slice_errors"] == 1 and "error_streak" not in item


def test_two_bad_slices_in_a_row_are_pushed_once_and_it_still_closes_at_1030(module, prefix, leg):
    def round_fn(desk, item):
        raise RuntimeError("行情查询超时")

    desk = Desk(module, prefix, at(9, 35, 10), new_item(), round_fn)
    item = desk.run()
    alerts = [p for p in desk.pushes if p[0][0] == "system_error"]
    assert len(alerts) == 1 and "连续两片出错" in alerts[0][0][1] and alerts[0][1]["level"] == "timeSensitive"
    assert item["finalized"] and item["done_reason"].startswith("10:30收口") and item["slice_errors"] == 11
    assert desk.pushes[-1][0][0] == "buy_result" and "执行出错" in desk.pushes[-1][0][2]


def test_a_failure_in_the_first_minute_is_retried_in_seconds(module, prefix, leg):
    """开盘第一片最值钱：还没报出委托时出错，2秒后就重试，不等5分钟；不算坏一片。"""
    seen = []

    def round_fn(desk, item):
        seen.append(desk.clock.now.time())
        if len(seen) <= 2:
            raise RuntimeError("QMT行情查询返回None")
        fill_slice(item)
        item.update(done=True, done_reason="目标金额已买足")

    item = Desk(module, prefix, at(9, 30, 0), new_item(), round_fn).run()
    assert seen == [datetime.time(9, 30, 0), datetime.time(9, 30, 2), datetime.time(9, 30, 4)]
    assert "slice_errors" not in item and "open_quote_pending" not in item


def test_no_fast_retry_once_an_order_has_been_sent(module, prefix, leg):
    seen = []

    def round_fn(desk, item):
        seen.append(desk.clock.now.time())
        if len(seen) == 1:
            fill_slice(item)
            raise RuntimeError("记录明细失败")
        item.update(done=True, done_reason="测试结束")

    item = Desk(module, prefix, at(9, 30, 0), new_item(), round_fn).run()
    assert seen == [datetime.time(9, 30, 0), datetime.time(9, 35, 10)] and item["filled_qty"] == 1000


def test_thread_failure_books_what_was_bought_and_calls(module, prefix, leg):
    """线程自己停了（不是某一片出错）：按已成交记账，推送并打电话。"""
    def round_fn(desk, item):
        fill_slice(item)
        desk.clock.sleep = Mock(side_effect=RuntimeError("时钟异常"))

    desk = Desk(module, prefix, at(9, 35, 10), new_item(), round_fn)
    with patch.object(module, "_sleep_until_slice", side_effect=RuntimeError("时钟异常")):
        item = desk.run()
    assert item["finalized"] and desk.booked[0]["shares"] == 1000
    title, kwargs = desk.pushes[-1][0][1], desk.pushes[-1][1]
    assert title == f"❌ {leg}开盘补仓线程异常" and kwargs == {"level": "critical", "call": True}
    assert "已成交的部分已记账" in desk.pushes[-1][0][2]


def test_thread_failure_is_reported_even_when_closing_also_fails(module, prefix, leg):
    def round_fn(desk, item):
        item.update(done=True, done_reason="目标金额已买足")

    desk = Desk(module, prefix, at(9, 35, 10), new_item(), round_fn, finalize=RuntimeError("收口失败"))
    desk.run()
    assert "还没记账" in desk.pushes[-1][0][2] and desk.pushes[-1][1]["call"] is True


def test_broken_trade_state_still_stops_the_process(module, prefix, leg):
    """记账失败走进程级恢复（SystemExit），不能被“单片兜错”吞掉后继续下单。"""
    def round_fn(desk, item):
        raise SystemExit(90)

    with pytest.raises(SystemExit):
        Desk(module, prefix, at(9, 35, 10), new_item(), round_fn).run()


# ---------- 撤单后的最终成交数 ----------

def place_one(module, prefix, fills):
    item, calls = dict(new_item(), slice_no=1), []

    def confirm(cfg, order_id, qty, tag, **kwargs):
        calls.append((tag, kwargs))
        return fills[len(calls) - 1]

    with patch_daemon("now_beijing", return_value=at(9, 35, 10)), \
         patch.object(module, f"_{prefix}_submit_buy", return_value=(True, "77", "")), \
         patch.object(module, "_confirm_fill", side_effect=confirm), \
         patch.object(module, "_try_cancel_order") as cancel, patch("time.sleep") as sleep:
        getattr(module, f"_{prefix}_place_slice")(item, {}, 1000, 10.2, "20261218", "09:40:10", "K|1")
    sleep.assert_not_called()
    return item, calls, cancel


def report(qty, terminal, status=0):
    return SimpleNamespace(filled_qty=qty, avg_price=10.1 if qty else 0.0, is_terminal=terminal, status_code=status, raw={})


def test_fills_that_arrive_around_the_cancel_are_counted(module, prefix, leg):
    item, calls, cancel = place_one(module, prefix, [report(300, False, 55), report(500, True, 53)])
    assert item["filled_qty"] == 500 and item["cost_amt"] == pytest.approx(5050.0)
    cancel.assert_called_once()
    assert calls[1] == (f"{leg}买入POV终态", {"timeout_sec": orders.REFILL_CANCEL_CONFIRM_SECONDS, "poll_sec": 2})


def test_known_partial_fill_survives_when_the_final_check_gets_no_answer(module, prefix, leg):
    item, _, _ = place_one(module, prefix, [report(300, False, 55), report(0, False)])
    assert item["filled_qty"] == 300


def test_finished_orders_are_not_cancelled_or_rechecked(module, prefix, leg):
    for fill in (report(1000, True, 56), report(0, True, 57)):
        item, calls, cancel = place_one(module, prefix, [fill])
        assert len(calls) == 1 and item["filled_qty"] == fill.filled_qty
        cancel.assert_not_called()
